"""Fresh original files, not archived verdict strings: trace an independent process requirement to its operands."""

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U07.checker import compare_row_values, cover_by_identity_and_keys, cover_by_keys, cover_by_number_and_name, require_citation_and_record
from audit.checkers.uaes.U16.checker import compare_symbols, cover_groups, require_imprint, require_marks_and_legend
from audit.contracts import AuditInput, GroupContextInput
from audit.models import FileSpan
from audit.presets import preset_rule
from audit.proofs import ClauseProof, Met, ScopeDefect, TargetDefect, UnreadGap, Violated
from openpyxl import Workbook, load_workbook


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


def _proof(result):
    proof = result if isinstance(result, ClauseProof) else result.proof
    assert isinstance(proof, ClauseProof)
    if not isinstance(result, ClauseProof):
        assert result.status == proof.status
        assert tuple(result.evidence.sources) == proof.cited_sources()
    return proof


def points(result):
    proof = _proof(result)
    assert proof.status == "NG", proof.derive_reason()
    defects = tuple(outcome.defect for outcome in proof.outcomes if isinstance(outcome, Violated))
    assert defects
    return defects


def gaps(result):
    return [point for point in _proof(result).proof_points() if isinstance(point, UnreadGap)]


def locs(point):
    sources = (point.source,) if isinstance(point, TargetDefect) else point.sources
    return [{**s.locator.model_dump(mode="json"), "file_version_id": s.file_version_id} for s in sources]


def test_citation_and_revision_have_independent_owners(tmp_path):
    path = tmp_path / "h.xlsx"
    rows = [["版本号", "修改日期", "修改内容", "修改人"], ["B", "2026-04-17", "变更加工参数"]]
    absent = points(require_citation_and_record(book(path, "记录", rows)))
    assert {p.point_id.split(":")[0] for p in absent} == {"lesson-citation", "revision-record"}
    rows[1].append("郑")
    (remain,) = points(require_citation_and_record(book(path, "记录", rows)))
    assert remain.point_id.startswith("lesson-citation")
    assert locs(remain)[0]["sheet"] == "记录"


@pytest.mark.parametrize("appendix", ["native", "scanned", "vector", "filled", "unclear", "reference"])
def test_pdf_native_citation_search_and_unread_revision_are_independent(tmp_path, appendix):
    path = tmp_path / "history.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=842, height=595)
        if appendix == "native":
            page.insert_text((45, 45), "Revision history")
        xs, ys = [40, 200, 360, 520, 680], [60, 90, 120]
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]))
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y))
        for x, text in zip(xs, ["Version", "Date", "Content", "Editor"], strict=False):
            page.insert_text((x + 5, 80), text)
        for x, text in zip(xs, ["B", "2026-04-17", "change"], strict=False):
            page.insert_text((x + 5, 110), text)
        page = doc.new_page(width=842, height=595)
        page.insert_text((45, 75), "Appendix")
        if appendix == "scanned":
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 20), False)
            pix.clear_with(128)
            page.insert_image(fitz.Rect(40, 100, 100, 120), pixmap=pix)
        elif appendix == "vector":
            page.draw_circle((50, 160), 7)
        elif appendix == "filled":
            page.draw_rect(fitz.Rect(50, 160, 68, 180), fill=(0, 0, 0))
        elif appendix == "unclear":
            page.insert_text((45, 120), "Lessons learned")
        elif appendix == "reference":
            page.insert_text((45, 120), "8D report TS-95: crimp fracture in lot A-15")
        doc.save(path)
    result = require_citation_and_record(path)
    assert result.status == ("NG" if appendix == "native" else "UNABLE")
    (revision,) = (gap for gap in gaps(result) if gap.point_id.startswith("revision-record"))
    if appendix == "native":
        assert [(source.locator.page, source.excerpt) for source in revision.sources] == [(1, "Revision history")]
        (citation,) = points(result)
        assert citation.point_id.startswith("lesson-citation")
        assert [(source.locator.page, tuple(source.locator.region)) for source in citation.sources] == [(1, (0, 0, 842, 595)), (2, (0, 0, 842, 595))]
    else:
        assert result.proof.proof_points() == tuple(gaps(result))


def test_score_verified_cells_and_distinct_arithmetic_operands(tmp_path):
    path = tmp_path / "s.xlsx"
    head = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "RPN", "建议措施", "责任人/目标完成日期"]
    rows = [head, ["变形", "安全", "偏移", 11, 4, 10, "无探测措施", 1, "改造夹具", "郑 2026-04-30"], ["扭曲", "安全", "错位", 9, 4, 10, "无探测措施", 359, "增加销钉", "郑 2026-04-30"]]
    result = compare_row_values(book(path, "PFMEA A", rows))
    rule = next(row for row in preset_rule("UAES", "U07").clauses if row.id == "PFMEA:2")
    verified = ProofChecker.check_evidence(_proof(result), target_version=path.name, allowed_versions={path.name}, rule_text=rule.text)
    assert verified.ok, verified.errors
    first = points(result)
    limit = next(p for p in first if isinstance(p, TargetDefect))
    assert limit.expect.value == 11 and limit.expect.upper == 10 and locs(limit)[0]["cell"] == "D2"
    arithmetic = next(p for p in first if p.point_id.startswith("risk-product"))
    assert {site["cell"] for site in locs(arithmetic)} == {"H3", "D3", "E3", "F3"}
    rows[2][7] = 360
    assert [p.point_id for p in points(compare_row_values(book(path, "PFMEA A", rows)))] == [limit.point_id]


def test_a_high_risk_row_names_its_columns_as_the_original_does_and_asks_only_for_what_it_lacks(tmp_path):
    path = tmp_path / "risk.xlsx"
    head = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "RPN", "Recommended Action 建议措施", "Responsibility & Target Date 责任者与目标完成日期"]
    rows = [head, ["变形", "安全", "偏移", 9, 2, 3, "目视", 54, "用已知成分的样块测量后进行比对", "进料检验员"], ["扭曲", "安全", "错位", 9, 2, 3, "目视", 54, None, None]]
    found = [p for p in points(compare_row_values(book(path, "PFMEA", rows))) if p.point_id.startswith("risk-action")]
    assert [(p.observation, p.requirement) for p in found] == [
        ("S=9，属高风险项，“责任者与目标完成日期”栏写的是“进料检验员”，没有写目标完成日期", "在“责任者与目标完成日期”栏写明目标完成日期，不留空，不填“无”“N/A”"),
        ("S=9，属高风险项，“建议措施”栏空着；“责任者与目标完成日期”栏空着", "在“建议措施”栏写明措施，在“责任者与目标完成日期”栏写明责任人和目标完成日期，不留空，不填“无”“N/A”"),
    ]


def test_bilingual_absence_does_not_count_as_an_action_or_hide_other_actions(tmp_path):
    head = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "建议措施", "责任人/目标完成日期"]
    rows = [head, *[["变形", "安全", cause, 9, 2, 3, 54, action, "李 2026-04-30"] for cause, action in enumerate(("なし None", "None|无", "复查标为 None 的记录并增加防错工装"), 1)]]
    defects = points(compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows)))
    assert [locs(d)[-1]["cell"] for d in defects if d.point_id.startswith("risk-action")] == ["H2", "H3"]


def test_an_empty_ap_cell_says_it_is_empty_and_a_written_one_what_it_says(tmp_path):
    path = tmp_path / "ap.xlsx"
    head = ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "探测\nDetect", "行动优先级", "建议措施", "责任人/目标完成日期"]
    rows = [head, ["变形", "外观", "偏移", 5, 4, 6, "目视", None, "无", ""], ["扭曲", "外观", "错位", 5, 4, 6, "目视", "Z", "无", ""]]
    found = [p for p in points(compare_row_values(book(path, "PFMEA", rows))) if p.point_id.startswith("risk-priority")]
    assert [(p.observation, locs(p)[0]["cell"]) for p in found] == [("AP 空着", "H2"), ("AP 写的是“Z”", "H3")]


def test_feature_class_is_not_a_defect_owned_by_the_reference_document(tmp_path):
    part = ["零件号", "P-943"]
    pf = book(
        tmp_path / "study.xlsx", "PFMEA", [part, ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"], ["椭圆度", "3±1", "变形", "夹持偏移", 5, 4, 6, "CC"]]
    )
    counterpart = book(tmp_path / "list.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["椭圆度", "3±1", "SC"]])
    (mismatch,) = points(cover_by_identity_and_keys(pf, batch(counterpart, "T12")))
    # Said like the empty or several-row case: which characteristic, what each side marks, and the PFMEA row to mark.
    assert mismatch.kind == "scope_defect"
    assert (mismatch.requirement, mismatch.observation) == ("PFMEA第3行的类别栏标“SC”，与特殊特性清单一致", "特性“椭圆度 3±1”在特殊特性清单标“SC”，PFMEA第3行“椭圆度”的类别栏写的是“CC”")
    assert [(site["sheet"], site["cell"]) for site in locs(mismatch)] == [("特殊特性清单", "C3"), ("PFMEA", "H3"), ("PFMEA", "A3")]
    pg = book(tmp_path / "pg.xlsx", "PGQP1", [part, ["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "公差"], ["孔深", "SC", "光学仪", "13±1"]])
    (absent,) = points(cover_by_keys(pf, batch(pg, "E12")))
    assert absent.kind == "scope_defect"
    assert {(site["sheet"], site.get("cell")) for site in locs(absent)[:2]} == {("PGQP1", "A3"), ("PGQP1", "D3")}
    assert all(site["kind"] == "xlsx_range" and site["sheet"] == "PFMEA" for site in locs(absent)[2:])


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_multi_part_list_requires_the_right_owner_and_an_independent_name(tmp_path):
    pf = book(
        tmp_path / "study.xlsx",
        "PFMEA",
        [["零件号", "P-943"], ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"], ["椭圆度", "3±1", "变形", "夹持偏移", 5, 4, 6, "CC"]],
    )
    scl = book(
        tmp_path / "list.xlsx",
        "特殊特性清单",
        [
            ["产品名称/零件号", "特殊特性名称", "特性值", "特性类别"],
            ["P-943A套筒", "外径", "13±1", "SC"],
            ["P-943套筒", "16#", "3±1", "CC"],
            ["P-943套筒", "17#椭圆度", "3±1", "CC"],
            ["P-944 P-943套筒", "端面", "0.1", "CC"],
        ],
    )
    result = cover_by_identity_and_keys(pf, batch(scl, "T12"))
    (missing,) = points(result)
    assert "独立" in missing.requirement and {s.locator.cell for s in missing.sources if s.file_version_id == "counterpart"} == {"A3", "B3", "C3", "D3"}
    assert any("第5行" in gap.reason and "所属物料" in gap.reason for gap in gaps(result))


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("role", "expected"), [("产品", "NG"), ("过程", "PASS")])
def test_only_a_process_characteristic_can_match_the_failure_cause(tmp_path, role, expected):
    part = ["零件号", "P-943"]
    pf = book(
        tmp_path / "study.xlsx", "PFMEA", [part, ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"], ["装配", "3±1", "变形", "椭圆度", 5, 4, 6, "CC"]]
    )
    headers = ["特殊特性名称", "特性值", "特性类别"] if role == "产品" else ["过程特殊特性", "过程特性值", "过程特性类别"]
    counterpart = book(tmp_path / "list.xlsx", "特殊特性清单", [part, headers, ["椭圆度", "3±1", "CC"]])
    result = cover_by_identity_and_keys(pf, batch(counterpart, "T12"))
    assert result.status == expected, result.suggestions


def test_feature_class_left_empty_or_alike_on_several_rows_is_located(tmp_path):
    # An empty class cell is said empty; several paired rows writing the same are one point naming them all.
    part = ["零件号", "P-943"]
    head = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    pf = book(
        tmp_path / "study.xlsx",
        "PFMEA",
        [part, head, ["椭圆度", "3±1", "变形", "夹持偏移", 5, 4, 6, None], ["孔深", "9±1", "超深", "刀具磨损", 5, 4, 6, "CC"], ["孔深", "9±1", "过浅", "刀具磨损", 5, 4, 6, "CC"]],
    )
    counterpart = book(tmp_path / "list.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["椭圆度", "3±1", "SC"], ["孔深", "9±1", "SC"]])
    empty, alike = points(cover_by_identity_and_keys(pf, batch(counterpart, "T12")))
    assert (empty.observation, empty.requirement) == ("特性“椭圆度 3±1”在特殊特性清单标“SC”，PFMEA第3行“椭圆度”的类别栏空着", "PFMEA第3行的类别栏标“SC”，与特殊特性清单一致")
    assert [site["cell"] for site in locs(empty)] == ["C3", "H3", "A3"]
    # Several PFMEA rows alike: each named by its own words, and only the one that is the counterpart takes the mark.
    assert alike.observation == "特性“孔深 9±1”在特殊特性清单第4行标“SC”；PFMEA第4行“孔深”、第5行“孔深”的类别栏写的是“CC”"
    assert alike.requirement == "PFMEA第4行、第5行中与特殊特性清单第4行对应的那一行，类别栏标“SC”"
    assert [site["cell"] for site in locs(alike)] == ["C4", "H4", "H5", "A4", "A5"]


def test_counterpart_rows_alike_but_marked_differently_never_ask_one_pfmea_row_for_both_marks(tmp_path):
    part = ["零件号", "P-943"]
    head = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    pf = book(tmp_path / "study.xlsx", "PFMEA", [part, head, ["1#垂直度", "Φ0.05", "超差", "夹持偏移", 5, 4, 6, "CC"]])
    rows = [["特殊特性名称", "特性值", "特性类别"], ["2#垂直度", "Φ0.05", "CC"], ["3#垂直度", "Φ0.05", "SC"]]
    counterpart = book(tmp_path / "list.xlsx", "特殊特性清单", [part, *rows])
    (point,) = points(cover_by_identity_and_keys(pf, batch(counterpart, "T12")))
    assert point.observation == "特性“3#垂直度 Φ0.05”在特殊特性清单第4行标“SC”（同名同规格的第3行“2#垂直度 Φ0.05”标“CC”）；PFMEA第3行“1#垂直度”的类别栏写的是“CC”"
    assert point.requirement == "PFMEA第3行与特殊特性清单第4行对应的，类别栏标“SC”；与同名同规格的另一行对应的，按那一行标"


def test_two_lists_marking_one_characteristic_differently_ask_the_lists_made_one(tmp_path):
    # The PFMEA row pairs with a row of each list; the lists disagree, so no mark of the PFMEA agrees with both: the
    # lists are made one first, every row named by its file.
    part = ["零件号", "P-943"]
    head = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    pf = book(tmp_path / "study.xlsx", "PFMEA", [part, head, ["1#垂直度", "Φ0.05", "超差", "夹持偏移", 5, 4, 6, "CC"]])
    first = book(tmp_path / "a.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["1#垂直度", "Φ0.05", "SC"], ["9#垂直度", "Φ0.05", "CC"]])
    second = book(tmp_path / "b.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["1#垂直度", "Φ0.05", "CC"]])
    items = [AuditInput(audit_id=name, file_url=str(path)) for name, path in (("a", first), ("b", second))]
    found = points(cover_by_identity_and_keys(pf, GroupContextInput(by_audit_id={item.audit_id: item for item in items}, by_doc_type={"T12": items})))
    (point,) = [point for point in found if point.kind == "scope_defect" and "类别" in point.requirement]
    assert point.observation == (
        "名称（不计编号）和规格相同的3行，两份特殊特性清单标的类别不同：《a.xlsx》第3行“1#垂直度 Φ0.05”标“SC”；《a.xlsx》第4行“9#垂直度 Φ0.05”标“CC”；《b.xlsx》第3行“1#垂直度 Φ0.05”标“CC”；"
        "PFMEA第3行“1#垂直度”的类别栏写的是“CC”"
    )
    assert point.requirement == "确定这一特性的类别，两份特殊特性清单都改成同一个类别，PFMEA第3行的类别栏照它标"
    # Every list's class cell named is located, where the lists are made one.
    assert {(site.get("file_version_id"), site["cell"]) for site in locs(point) if site["sheet"] == "特殊特性清单"} == {("a", "C3"), ("a", "C4"), ("b", "C3")}


def test_classes_written_apart_by_a_space_are_two_classes(tmp_path):
    # 「3 5」 is 3 and 5 (as 「3,5」), not an unknown code 35: the lists disagreeing on it is said like any other class.
    part = ["零件号", "P-943"]
    head = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    pf = book(tmp_path / "study.xlsx", "PFMEA", [part, head, ["58#同轴度", "Φ0.08 C-D", "超差", "夹持偏移", 5, 4, 6, "3 5"]])
    first = book(tmp_path / "a.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["58#同轴度", "Φ0.08 C-D", "3 5"]])
    second = book(tmp_path / "b.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["60#同轴度3", "Φ0.08 C-D", "3"]])
    items = [AuditInput(audit_id=name, file_url=str(path)) for name, path in (("a", first), ("b", second))]
    found = points(cover_by_identity_and_keys(pf, GroupContextInput(by_audit_id={item.audit_id: item for item in items}, by_doc_type={"T12": items})))
    (point,) = [point for point in found if point.kind == "scope_defect" and "类别" in point.requirement]
    assert point.observation == (
        "名称（不计编号）和规格相同的两行，两份特殊特性清单标的类别不同：《a.xlsx》第3行“58#同轴度 Φ0.08 C-D”标“3 5”；《b.xlsx》第3行“60#同轴度3 Φ0.08 C-D”标“3”；"
        "PFMEA第3行“58#同轴度”的类别栏写的是“3 5”"
    )


def test_rows_of_one_list_asking_the_same_pfmea_rows_for_the_same_class_are_one_point(tmp_path):
    # Two rows of one list alike by name and specification, marked alike, pair with the same PFMEA rows; the other list
    # marks them differently. Both ask the same cells for the same thing: one point listing every row of both lists,
    # still complete. With two lists, a row of one list alone is called by its file.
    part = ["零件号", "P-943"]
    head = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    pf = book(
        tmp_path / "study.xlsx",
        "PFMEA",
        [part, head, ["2#粗糙度", "Rz25", "超差", "刀具磨损", 5, 4, 6, "CC"], ["3#粗糙度", "Rz25", "超差", "刀具磨损", 5, 4, 6, "CC"], ["椭圆度", "3±1", "变形", "夹持偏移", 5, 4, 6, None]],
    )
    head = ["特殊特性名称", "特性值", "特性类别"]
    first = book(tmp_path / "a.xlsx", "特殊特性清单", [part, head, ["3#粗糙度", "Rz25", "SC"], ["1#粗糙度", "Rz25", "SC"], ["椭圆度", "3±1", "SC"]])
    second = book(tmp_path / "b.xlsx", "特殊特性清单", [part, head, ["2#粗糙度", "Rz25", "CC"], ["3#粗糙度", "Rz25", "CC"]])
    items = [AuditInput(audit_id=name, file_url=str(path)) for name, path in (("a", first), ("b", second))]
    result = cover_by_identity_and_keys(pf, GroupContextInput(by_audit_id={item.audit_id: item for item in items}, by_doc_type={"T12": items}))
    alike, alone = points(result)
    assert not gaps(result)
    assert alike.observation == (
        "名称（不计编号）和规格相同的4行，两份特殊特性清单标的类别不同：《a.xlsx》第3行“3#粗糙度 Rz25”标“SC”；《a.xlsx》第4行“1#粗糙度 Rz25”标“SC”；"
        "《b.xlsx》第3行“2#粗糙度 Rz25”标“CC”；《b.xlsx》第4行“3#粗糙度 Rz25”标“CC”；PFMEA第3行“2#粗糙度”、第4行“3#粗糙度”的类别栏写的是“CC”"
    )
    assert alike.requirement == "确定这几个特性各自的类别，两份特殊特性清单对同一特性标成一样，PFMEA第3行、第4行的类别栏照它标"
    assert {(site.get("file_version_id"), site["cell"]) for site in locs(alike) if site["sheet"] == "特殊特性清单"} == {("a", "C3"), ("a", "C4"), ("b", "C3"), ("b", "C4")}
    assert (alone.observation, alone.requirement) == ("《a.xlsx》第5行“椭圆度 3±1”标“SC”，PFMEA第5行“椭圆度”的类别栏空着", "PFMEA第5行的类别栏标“SC”，与《a.xlsx》一致")


def test_two_list_rows_asking_one_pfmea_row_for_one_class_are_one_complete_point(tmp_path):
    part = ["零件号", "P-943"]
    head = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    pf = book(tmp_path / "study.xlsx", "PFMEA", [part, head, ["粗糙度", "Ra1.6", "超差", "刀具磨损", 5, 4, 6, "CC"]])
    counterpart = book(tmp_path / "list.xlsx", "特殊特性清单", [part, ["特殊特性名称", "特性值", "特性类别"], ["93#粗糙度", "Ra1.6", "SC"], ["91#粗糙度", "Ra1.6", "SC"]])
    result = cover_by_identity_and_keys(pf, batch(counterpart, "T12"))
    (point,) = points(result)
    # Both failures are told by the one point: the clause's diagnosis is complete.
    assert not gaps(result)
    assert point.observation == "特性“93#粗糙度 Ra1.6”、“91#粗糙度 Ra1.6”在特殊特性清单标“SC”，PFMEA第3行“粗糙度”的类别栏写的是“CC”"
    assert point.requirement == "PFMEA第3行的类别栏标“SC”，与特殊特性清单一致"


def test_same_failure_scored_differently_is_located_on_both_rows(tmp_path):
    # The second row's failure mode is merged from the first: its scores still locate the point.
    path = tmp_path / "same.xlsx"
    book(
        path,
        "PFMEA",
        [["潜在失效模式", "潜在失效原因", "预防控制", "探测控制", "严重度", "频度", "探测度"], ["变形", "夹持偏移", "首检", "目视", 6, 2, 3], [None, "夹持偏移", "首检", "目视", 7, 2, 3]],
    )
    workbook = load_workbook(path)
    workbook.active.merge_cells("A2:A3")
    workbook.save(path)
    (same,) = [p for p in points(compare_row_values(path)) if p.point_id.startswith("equal-condition-scores")]
    assert (same.requirement, same.observation) == ("同一失效的评分改成一致", "第2、3行失效模式、起因、控制相同，S/O/D 写成6/2/3和7/2/3")
    assert {"E2", "F2", "G2", "E3", "F3", "G3"} <= {site["cell"] for site in locs(same)}


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_pdf_control_description_is_bound_to_its_cell_when_page_text_interleaves_columns(tmp_path, native_table_pdf):
    path = tmp_path / "risk.pdf"
    cells = native_table_pdf(
        path,
        [
            ["潜在失效模式", "潜在失效原因", "预防\nPrevent", "严重度", "频度", "探测度", "RPN"],
            ["弯曲", "压力偏高", "Operators follow WI", "4", "2", "4", "32"],
        ],
    )
    # The PDF writes the scores before the second line of the very same control.
    with fitz.open(path) as pdf:
        _, (left, _, _, bottom) = cells["C2"]
        pdf[0].insert_text((left + 5, bottom - 4), "员工按作业指导书操作", fontname="china-s", fontsize=7)
        pdf.saveIncr()
    (defect,) = points(compare_row_values(path))
    assert defect.point_id.startswith("description-预防控制")
    assert any("Operators follow WI" in site.excerpt and "员工按作业指导书操作" in site.excerpt for site in defect.sources)


@pytest.mark.parametrize("separator", [True, False])
def test_pdf_neighbouring_scores_need_an_independent_row_boundary(tmp_path, separator):
    from audit.checker_core import proof_text_reader

    path = tmp_path / "risk.pdf"
    rows = [
        ["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "RPN"],
        ["弯曲", "压力偏高", "4", "4", "2", "32"],
        ["弯曲", "压力偏高", "4", "4", "3", "48"],
    ]
    with fitz.open() as document:
        page = document.new_page(width=700, height=300)
        for x in range(40, 641, 100):
            page.draw_line((x, 40), (x, 160))
        for y in [40, 80, 160]:
            page.draw_line((40, y), (640, y))
        page.draw_line((40, 120), (440, 120))
        if separator:
            page.draw_line((540, 120), (640, 120))
        for i, row in enumerate(rows):
            for j, word in enumerate(row):
                page.insert_text((46 + j * 100, 65 + i * 40), word, fontname="china-s" if not word.isdigit() else "helv", fontsize=11)
        document.save(path)

    result = compare_row_values(path)
    if not separator:
        assert result.status == "UNABLE"
        assert gaps(result)
        return
    (difference,) = points(result)
    assert difference.point_id.startswith("equal-condition-scores")
    digits = [source for source in difference.sources if source.excerpt in {"2", "3"}]
    assert len(digits) == 2 and all(s.locator.page == 1 and s.locator.region for s in digits)
    assert digits[0].locator.region[3] <= digits[1].locator.region[1]
    rule = next(row for row in preset_rule("UAES", "U07").clauses if row.id == "PFMEA:2")
    checked = ProofChecker.check_evidence(_proof(result), target_version=path.name, allowed_versions={path.name}, rule_text=rule.text, text_reader=proof_text_reader({path.name: path}))
    assert checked.ok, checked.errors


@pytest.mark.parametrize(
    ("operation", "function", "mode", "cause", "control", "expected"),
    [
        ("脱脂", "脱脂 Cleaning/Washing", "表面油渍", "浓度偏低", "首检", "PASS"),
        ("预热", "升温", "工件开裂", "预热温度过低", "预热炉温度联锁", "PASS"),
        ("预热", "升温", "工件开裂", "预热温度过低", "抽检", "UNABLE"),
        ("预热", "升温", "工件开裂", "前序预热过低", "发现预热异常则停机", "UNABLE"),
        ("预热", "冷却", "工件开裂", "预热后冷却过快", "预热后检查冷却速度", "UNABLE"),
        ("手工喷漆", "手工喷粉", "颜色错误", "重复喷漆", "检查配方", "UNABLE"),
        ("喷砂", "喷丸", "表面异常", "喷砂压力过低", "喷砂压力监控", "NG"),
        ("密封", None, "密封性检测", "泄漏", "首检", "PASS"),
        ("密封", None, "密封性检测", "见附件", "首检", "UNABLE"),
        ("脱脂", None, "外观异常", "温度异常", "首检", "UNABLE"),
    ],
)
def test_same_number_requires_evidence_of_the_actual_operation(tmp_path, operation, function, mode, cause, control, expected):
    flow = book(tmp_path / "chart.xlsx", "过程流程图", [["STP工序号", "过程描述\nProcess description"], [10, "脱脂"], [20, operation]])
    analysis = book(
        tmp_path / "study.xlsx",
        "PFMEA",
        [
            ["工序号", "项目/功能", "潜在失效模式", "潜在失效原因", "预防\nPrevent", "严重度", "频度", "探测度"],
            [10, "脱脂", "表面油渍", "时间不足", "计时器", 4, 5, 3],
            [20, function, mode, cause, control, 4, 4, 3],
        ],
    )
    result = cover_by_number_and_name(analysis, batch(flow, "过程流程图"))
    assert result.status == expected, result.suggestions
    if expected == "PASS":
        assert "C3" in {getattr(source.locator, "cell", None) for source in _proof(result).cited_sources()}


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


def test_flow_feature_cites_no_classification_lane_and_quotes_no_unread_words(tmp_path):
    # A lane headed "Classification" also matches the characteristic headings; English wording is not quoted as Chinese.
    rows = [["STP工序号", "过程分类 Classification", "过程描述\nProcess description", "产品特性", "标识Identification"], ["10", "○", "压接", "Critical characteristic: bore", "K1"]]
    rows.append(["注释Notes", "○加工", "K1 关键工序"])
    (feature,) = points(require_marks_and_legend(book(tmp_path / "lane.xlsx", "过程流程图", rows)))
    assert [s["cell"] for s in locs(feature)] == ["D2"]
    # The cell read is quoted as written, its value included.
    assert feature.observation == "特性栏写有“Critical characteristic: bore”，没有 CC、SC、YC、YS、★、◆ 符号"


def test_flow_feature_label_read_in_a_lane_cites_that_lane(tmp_path):
    # The label stands in a lane headed "特性分类", not in a characteristic cell: the quote names and cites that cell.
    rows = [["STP工序号", "特性分类", "过程描述\nProcess description", "产品特性"], ["10", "关键特性：", "压接", "外径"], ["20", None, "装配", "长度"], ["注释Notes", "K 关键工序"]]
    (feature,) = [p for p in points(require_marks_and_legend(book(tmp_path / "lane.xlsx", "过程流程图", rows))) if p.point_id.startswith("feature-classification")]
    assert [s["cell"] for s in locs(feature)] == ["D2", "B2"]
    assert feature.observation == "“特性分类”栏写有“关键特性：”，没有 CC、SC、YC、YS、★、◆ 符号"


def test_explicit_no_special_characteristic_does_not_require_a_symbol(tmp_path):
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "产品特性"], ["10", "K", "压接", "特殊特性：无"], ["注释Notes", "K 关键工序"]]
    result = require_marks_and_legend(book(tmp_path / "none.xlsx", "过程流程图", rows))
    assert result.status == "UNABLE" and gaps(result)


def test_flow_feature_quote_starts_at_the_label(tmp_path):
    # A label past the first 30 characters is still in the quote: it is what made the row's feature key.
    said = "外径Φ25±0.05mm，圆度0.01，表面粗糙度Ra0.8，端面跳动0.02，关键特性：外径"
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "产品特性"], ["10", "K", "压接", said], ["注释Notes", "K 关键工序"]]
    (feature,) = points(require_marks_and_legend(book(tmp_path / "long.xlsx", "过程流程图", rows)))
    assert feature.observation == "特性栏写有“…关键特性：外径”，没有 CC、SC、YC、YS、★、◆ 符号"


def test_imprint_absence_needs_a_complete_inventory_of_graphics(tmp_path, monkeypatch):
    path = book(tmp_path / "plain.xlsx", "过程流程图", [["STP工序号", "过程描述"], ["10", "压接"]])
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda *args, **kwargs: {"controlled_stamp": None})
    result = require_imprint(path)
    assert result.status == "NG" and not gaps(result)
    assert {site["sheet"] for site in locs(points(result)[0])} == {"过程流程图"}
    _overlay(path, 1, 1)
    result = require_imprint(path)
    assert result.status == "UNABLE" and gaps(result)


def test_flow_mark_checks_are_independent(tmp_path):
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "产品特性"], ["10", "○", "压接", "关键特性：耐压值"], ["注释Notes", "SC 特殊特性"]]
    result = require_marks_and_legend(book(tmp_path / "native.xlsx", "过程流程图", rows))
    assert {p.point_id.split(":")[0] for p in points(result)} == {"key-operation", "feature-classification"}
    assert not gaps(result)
    rows[-1][1] = "○ 加工"
    rows[0][3], rows[1][3] = "特殊特性", "耐压值"
    result = require_marks_and_legend(book(tmp_path / "unaligned.xlsx", "过程流程图", rows))
    assert {p.point_id.split(":")[0] for p in points(result)} == {"key-operation", "feature-classification", "legend"}
    feature = next(p for p in points(result) if p.point_id.startswith("feature-classification"))
    assert {s["cell"] for s in locs(feature)} == {"D1", "D2"}


@pytest.mark.parametrize(
    ("definitions", "unread", "expected"),
    [
        (["○ 加工", "SC 特殊特性"], [], "NG"),
        (["K1 关键工序", "SC 特殊特性"], [], "NG"),
        (["K1 关键工序", "SC 特殊特性"], ["右下图例"], "UNABLE"),
        (["K 关键工序", "SC 特殊特性"], [], "PASS"),
    ],
)
def test_flow_legend_defines_the_marks_actually_used(tmp_path, monkeypatch, definitions, unread, expected):
    from audit.checker_lib.uaes.process_flow import Chart, MarkLegend
    from audit.models import ExcelSheet

    rows = [
        ["STP工序号", "加工", "过程描述\nProcess description", "产品特性", "标识Identification"],
        ["10", "○", "压接", "特殊特性：耐压值 SC", "K1"],
        ["20", "○", "装配", "", "K2"],
        ["注释Notes", "K1 关键工序", "SC 特殊特性"],
    ]
    monkeypatch.setattr(Chart, "mark_legends", lambda self: [(ExcelSheet(sheet="过程流程图"), MarkLegend(entries=definitions, unread=unread))])
    result = require_marks_and_legend(book(tmp_path / "symbols.xlsx", "过程流程图", rows))
    assert result.status == expected
    if expected == "NG":
        (missing,) = points(result)
        assert missing.point_id.startswith("legend")


def test_missing_key_mark_preserves_independent_batch_question(tmp_path):
    # No key-operation mark; the characteristic column is headed but blank while the batch holds a control plan.
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "产品特性"], ["10", "○", "压接", None], ["注释Notes", "SC 特殊特性"]]
    plan = book(tmp_path / "plan.xlsx", "控制计划", [["零件号", "P-943"]])
    result = require_marks_and_legend(book(tmp_path / "native.xlsx", "过程流程图", rows), batch(plan, "控制计划"))
    assert [p.point_id.split(":")[0] for p in points(result)] == ["key-operation"]
    assert [gap.point_id for gap in gaps(result)] == ["related-features"]


def _overlay(path, col, row):
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
    from PIL import Image as Picture

    Picture.new("RGB", (8, 8)).save(path.with_suffix(".png"))
    workbook = load_workbook(path)
    picture = Image(path.with_suffix(".png"))
    picture.anchor = TwoCellAnchor(_from=AnchorMarker(col=col, row=row), to=AnchorMarker(col=col + 1, row=row + 1))
    workbook.active.add_image(picture)
    workbook.save(path)
    workbook.close()


def test_flow_feature_row_under_a_picture_keeps_the_diagnosis_open(tmp_path):
    # A declared characteristic under a picture is neither reported nor checked: the one point is not the whole diagnosis.
    head = ["STP工序号", "加工", "过程描述\nProcess description", "产品特性"]
    rows = [head, ["10", "压接 K", "压接", "关键特性：耐压值"], ["20", "○", "装配", "特殊特性：扭矩"], ["30", "○", "焊接", "CC 熔深"], ["注释Notes", "CC 关键特性", "K 关键工序"]]
    path = book(tmp_path / "picture.xlsx", "过程流程图", rows)
    _overlay(path, 3, 2)
    result = require_marks_and_legend(path)
    assert [p.point_id.split(":")[0] for p in points(result)] == ["feature-classification"]
    assert gaps(result)


@pytest.mark.parametrize("case", ["earlier_defect", "later_defect", "wrong_object", "unavailable", "repaired"])
def test_a_symbol_defect_does_not_decide_an_independent_station(tmp_path, case):
    header = ["STP工序号", "符号", "过程描述\nProcess description"]
    first = [header, ["10", "○", "压接"], ["20", "○" if case == "repaired" else None, "装配"], ["注释Notes", "○加工", "□检验", "△搬运"]]
    second = [header, ["30", "□", "最终检验"], ["40", "△", "气检"]]
    path = tmp_path / "two.xlsx"
    workbook = Workbook()
    for i, rows in enumerate([second, first] if case == "later_defect" else [first, second]):
        ws = workbook.create_sheet(f"过程流程图{i + 1}")
        for row in rows:
            ws.append(row)
    del workbook["Sheet"]
    workbook.save(path)
    pfmea = book(tmp_path / "pfmea.xlsx", "PFMEA", [["工序号", "工序名称", "失效模式", "测试对象"], ["40", "气密性检测", "泄漏", "外壳"]])
    cp = book(tmp_path / "cp.xlsx", "CP", [["工序号", "工序名称", "测试对象"], ["40", "气密", "阀芯" if case == "wrong_object" else "外壳"]])
    items = {p.stem: AuditInput(audit_id=p.stem, file_url=str(p)) for p in (pfmea, cp)}
    files = {"潜在过程失效模式及后果分析": [items["pfmea"]], "控制计划": [items["cp"]]}
    group = GroupContextInput(by_doc_type=files, by_audit_id=items, unavailable_files={"cp": "控制计划"} if case == "unavailable" else {})
    result = compare_symbols(path, group)
    if case == "repaired":
        assert result.status == "PASS", result.suggestions
    else:
        assert [p.point_id.split(":")[0] for p in points(result)] == ["operation-symbol"]
    related = {s.file_version_id for s in result.proof.scope.searched_sources if s.file_version_id in items}
    assert related == ({"pfmea"} if case == "unavailable" else {"pfmea", "cp"})
    pending = [g for g in gaps(result) if "工序40" in g.reason]
    assert bool(pending) == (case in {"wrong_object", "unavailable"})


def test_symbol_conflict_and_unconfirmed_test_station_are_both_reported(tmp_path):
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "压接"], ["20", "□", "装配"], ["30", "△", "气密测试"]]
    rows.append(["注释Notes", "○加工", "□检验", "△搬运"])
    result = compare_symbols(book(tmp_path / "conflict.xlsx", "过程流程图", rows))
    assert result.status == "NG"
    assert [p.point_id.split(":")[0] for p in points(result)] == ["activity-symbol"]
    assert any("工序30" in gap.reason for gap in gaps(result))


def test_flow_bold_on_every_operation_is_not_said_absent(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.styles import Font

    # Every operation bold: bold sets none apart, so NG stands, but the observation must not say there is no bold.
    path = book(tmp_path / "bold.xlsx", "过程流程图", [["STP工序号", "加工", "过程描述\nProcess description", "产品特性"], ["10", "○", "压接", None], ["20", "○", "装配", None]])
    workbook = load_workbook(path)
    for row in workbook.active.iter_rows(min_row=2, max_row=3):
        for cell in row:
            cell.font = Font(bold=True)
    workbook.save(path)
    (point,) = [p for p in points(require_marks_and_legend(path)) if p.point_id.startswith("key-operation")]
    assert "只用在部分工序上的加粗、底色或虚框" in point.observation


def test_flow_key_operation_can_be_marked_in_its_own_column(tmp_path):
    head = ["STP工序号", "符号", "过程描述\nProcess description", "关键工序", "产品特性", "特殊特性", "标识Identification"]
    rows = [head, ["10", "○", "压接", "K", None, None, None], ["20", "○", "装配", None, None, None, None], ["注释Notes", "K 关键工序"]]
    result = require_marks_and_legend(book(tmp_path / "key.xlsx", "过程流程图", rows))
    assert result.status == "UNABLE" and gaps(result)
    assert any(getattr(site.locator, "cell", "") == "D2" for site in result.proof.cited_sources())


def test_flow_key_operation_with_description_left_of_step_names_only_those_columns(tmp_path):
    # The description left of the step: no column lies between them, so the column between is not said read.
    rows = [["过程描述\nProcess description", "设备", "STP工序号", "过程分类代码"], ["压接", "★", "10", "J"], ["装配", None, "20", "Q"]]
    (point,) = [p for p in points(require_marks_and_legend(book(tmp_path / "left.xlsx", "过程流程图", rows))) if p.point_id.startswith("key-operation")]
    assert "工序号至过程描述" not in point.observation and point.observation.startswith("工序行的工序号栏、过程描述栏及“过程分类代码”栏")


def test_flow_symbols_claim_only_the_lanes_read(tmp_path):
    # Symbols right of the description were never read: the points say so of the classification lane only.
    rows = [["STP工序号", "分类", "过程描述\nProcess description", "加工", "检验"], ["10", None, "压接", "○", None], ["20", None, "装配", None, "□"], ["注释Notes", "○加工 □检验"]]
    result = compare_symbols(book(tmp_path / "right.xlsx", "过程流程图", rows))
    found = [p for p in points(result) if p.point_id.startswith("operation-symbol")]
    assert found and all(p.observation == "本工序的“分类”栏没有过程分类符号" for p in found)
    assert gaps(result)
    rows = [["STP工序号", "符号", "过程描述\nProcess description", "检验"], ["10", "○", "压接", None], ["20", "○", "最终检验", "□"], ["注释Notes", "○加工", "□检验"]]
    result = compare_symbols(book(tmp_path / "inspect.xlsx", "过程流程图", rows))
    (inspection,) = [p for p in points(result) if p.point_id.startswith("inspection-symbol")]
    # The observation names the lane read, not the "检验" lane right of the description.
    assert inspection.observation.startswith("本工序“符号”栏标的是") and gaps(result)


def test_flow_comparison_anchors_the_operation_and_legend(tmp_path):
    path = tmp_path / "inspection.xlsx"
    rows = [["STP工序号", "加工", "检验", "过程描述\nProcess description"], ["10", "○", None, "最终检验"], ["注释Notes", "○加工", "□检验"]]
    (error,) = points(compare_symbols(book(path, "过程流程图", rows)))
    assert error.point_id.startswith("inspection-symbol")
    assert {s.excerpt for s in error.sources} >= {"最终检验", "○加工"}
    rows[1][1:3] = [None, "□"]
    assert compare_symbols(book(path, "过程流程图", rows)).status == "PASS"


def test_flow_code_list_fails_item_one_only(tmp_path):
    # Codes written only in a code column: the legend reader holds graphic definitions only, so "J=加工" is not read and
    # neither a missing legend nor an undefined code is claimed.
    rows = [["STP工序号", "过程分类代码", "过程描述\nProcess description"], ["10", "J", "装配"], ["20", "Q", "最终检验"], ["注释Notes", "J=加工；Q=检验", "○加工"]]
    result = compare_symbols(book(tmp_path / "codes.xlsx", "过程流程图", rows))
    assert [p.point_id.split(":")[0] for p in points(result)] == ["classification-graphics"]
    # Items 2 to 4 were not checked on a text list: the one finding is not the whole diagnosis.
    assert gaps(result)


def test_flow_column_graphics_are_not_read_as_classification(tmp_path):
    # A glyph in a "流程" column right of the description is not read: the code lane is judged as before.
    head = ["STP工序号", "过程分类代码", "过程描述\nProcess description", "流程"]
    rows = [head, ["10", None, "装配", "○"], ["20", "Q", "最终检验", "□"], ["注释Notes", "J=加工；Q=检验"]]
    assert "operation-symbol" in [p.point_id.split(":")[0] for p in points(compare_symbols(book(tmp_path / "empty.xlsx", "过程流程图", rows)))]
    rows = [head, ["10", "J", "装配", "○"], ["20", "X", "最终检验", "□"], ["注释Notes", "J=○加工；Q=□检验"]]
    result = compare_symbols(book(tmp_path / "coded.xlsx", "过程流程图", rows))
    assert result.status == "NG" and "X" in result.suggestions, result.suggestions
    rows = [head, ["10", "J", "装配", "○"], ["20", "Q", "最终检验", None], ["注释Notes", "J=加工；Q=检验"]]
    assert [p.point_id.split(":")[0] for p in points(compare_symbols(book(tmp_path / "bare.xlsx", "过程流程图", rows)))] == ["classification-graphics"]


def test_unread_lane_text_is_not_called_a_graphic(tmp_path):
    rows = [["STP工序号", "加工", "过程分类代码", "过程描述\nProcess description"], ["10", None, "J", "装配"], ["20", "√", None, "检验"], ["注释Notes", "J=加工"]]
    result = compare_symbols(book(tmp_path / "tick.xlsx", "过程流程图", rows))
    (point,) = points(result)
    assert point.observation.startswith("“过程分类代码”栏只写了“J”，标代码的工序行的“加工”栏")
    assert "未读图形" not in result.suggestions and "工序20“检验”的符号区域未读全" in result.suggestions


def test_flow_code_list_claims_only_the_lanes_read(tmp_path):
    # Glyphs right of the description, outside a flow column, were never read: the point cites the classification lanes
    # and says nothing of them.
    rows = [["STP工序号", "过程分类代码", "过程描述\nProcess description", "备注"], ["10", "J", "装配", "○"], ["20", "Q", "最终检验", "□"], ["注释Notes", "J=加工；Q=检验"]]
    result = compare_symbols(book(tmp_path / "codes.xlsx", "过程流程图", rows))
    (point,) = points(result)
    assert point.point_id.startswith("classification-graphics")
    assert "文字列表" not in result.suggestions
    assert "全图" not in point.observation and "只标在代码栏" not in result.suggestions
    assert [(s["start"], s["end"]) for s in locs(point)] == [("B2", "B3")]


def test_flow_pass_names_the_lanes_read(tmp_path):
    # With the description left of the step no lane lies between them: the pass names the code column read.
    rows = [["过程描述\nProcess description", "STP工序号", "过程分类代码"], ["压接", "10", "J"], ["最终检验", "20", "Q"], ["注释Notes", "J=○加工；Q=□检验"]]
    result = compare_symbols(book(tmp_path / "left.xlsx", "过程流程图", rows))
    assert result.status == "PASS", result.suggestions
    assert "工序号与过程描述之间" not in result.suggestions and "“过程分类代码”栏的符号均有图例定义" in result.suggestions


def test_flow_undefined_symbol_cites_the_operation_and_read_legend(tmp_path):
    # The legend reader holds two written forms only, so "not defined in the legend" stays NG but is not located.
    rows = [["STP工序号", "加工", "检验", "过程描述\nProcess description"], ["10", "◇", None, "最终检验"], ["20", "○", None, "压接"], ["注释Notes", "○加工", "□检验"]]
    result = compare_symbols(book(tmp_path / "undefined.xlsx", "过程流程图", rows))
    assert result.status == "NG" and "◇" in result.suggestions
    (undefined,) = points(result)
    assert isinstance(undefined, ScopeDefect) and undefined.point_id.startswith("undefined-symbol:◇")
    assert locs(undefined)[0]["cell"] == "B2"
    assert any("两个文字形式" in gap.reason for gap in gaps(result))


def test_closed_scope_exposes_each_missing_node_not_the_last_good_row(tmp_path):
    path = tmp_path / "terms.xlsx"
    rows = [["来料免检"], ["发运免检"], ["拟设置异常处理工序"]]
    result = cover_groups(book(path, "提交说明", rows))
    assert {p.point_id for p in points(result)} == {"node:异常处理", "node:成品仓储与交付"}
    assert all(locs(p) == [{"kind": "xlsx_range", "sheet": "提交说明", "start": "A1", "end": "A3", "file_version_id": path.name}] for p in points(result))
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
        monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: dict(fully_examined=next(responses), seal_present=False, controlled_stamp=False, bbox=[]))
        return require_imprint(path)

    open_result = run()
    assert open_result.status == "UNABLE" and not any(p.kind == "scope_defect" for p in _proof(open_result).proof_points())
    receipts[1] = True
    (imprint,) = points(run())
    assert {s["page"] for s in locs(imprint)} == {1, 2}


def test_illegible_imprint_cites_only_the_page_it_was_seen_on(tmp_path, monkeypatch):
    path = tmp_path / "stamp.pdf"
    with fitz.open() as doc:
        for text in ("Flow chart", "Second sheet"):
            doc.new_page().insert_text((40, 50), text)
        doc.save(path)
    readings = iter(
        (
            dict(fully_examined=True, seal_present=False, controlled_stamp=False, bbox=[]),
            dict(fully_examined=True, seal_present=True, controlled_stamp=None, bbox=[100, 100, 300, 300]),
            dict(seal_present=True, legible=False, text=""),
        )
    )
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: next(readings))
    (imprint,) = points(require_imprint(path))
    assert imprint.observation == "有疑似印章，但章内文字或受控标识看不清"
    assert {s["page"] for s in locs(imprint)} == {2}


@pytest.mark.parametrize("prevention", ["操作员按照作业指导书作业", "Operators follow the WI to clean parts.\n员工按作业指导书操作"])
def test_product_error_does_not_hide_independent_scoring_contradictions(tmp_path, prevention):
    rows = [
        ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "预防\nPrevent"],
        ["变形", "安全", "偏移", 5, 2, 4, 39, prevention],
    ]
    result = compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows))
    assert {frozenset(site["cell"] for site in locs(p)) for p in points(result)} == {
        frozenset({"D2", "E2", "F2", "G2"}),
        frozenset({"B2", "D2"}),
        frozenset({"H2", "E2"}),
    }


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_pfmea_retains_the_first_and_last_defects_around_a_timed_out_batch(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    import documents.ai as ai
    from audit.proofs import ReadFailure

    def observe(task, *, prompt, **_kwargs):
        fields = json.loads(prompt)
        if "第18项后果" in fields.values():
            raise ai.AIError("timeout", "timed out")
        return SimpleNamespace(output={key: {"state": "other"} for key in fields})

    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    monkeypatch.setattr(ai, "run_json", observe)
    rows = [["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "探测\nDetect"]]
    rows += [[f"变形{i}", f"第{i}项后果", "偏移", 5, 4, 4, 79 if i in (1, 35) else 80, "自动防错"] for i in range(1, 36)]
    result = compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows))
    assert [receipt.failure for receipt in result.proof.text_readings] == [None, ReadFailure.TIMEOUT, None]
    assert {s.locator.cell for point in points(result) for s in point.sources if s.locator.cell.startswith("G")} == {"G2", "G36"}
    assert {s.locator.cell for gap in gaps(result) if "超时" in gap.reason for s in gap.sources} == {f"B{i}" for i in range(18, 34)}
    location_sets = [frozenset(s.locator.cell for s in outcome.witnesses) for outcome in result.proof.outcomes if isinstance(outcome, Met)]
    observed = [cells for cells in location_sets if any(cell.startswith("B") for cell in cells)]
    assert len(observed) == len(set(observed))
    assert set(observed) == {frozenset({f"B{i}", f"D{i}"}) for i in range(2, 37) if i not in range(18, 34)}
    assert not any(s.locator.cell.startswith("B") for defect in points(result) for s in defect.sources)


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_pfmea_control_reading_requires_its_own_occurrence_and_severity_when_both_apply(tmp_path):
    rows = [
        ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "预防\nPrevent", "探测\nDetect"],
        ["变形", "安全", "偏移", 9, 1, 4, 36, "物理防错", "自动防错"],
        ["变形", "安全", None, 9, None, 4, 36, "物理防错", "自动防错"],
        ["变形", "安全", None, 9, None, 4, 36, "作业指导书", "自动防错"],
    ]
    result = compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows))
    observed = [{s.locator.cell for s in outcome.witnesses} for outcome in result.proof.outcomes if isinstance(outcome, Met)]
    assert {"B2", "D2"} in observed and {"H2", "D2", "E2"} in observed
    assert not any(cells & {"H3", "H4"} for cells in observed)
    assert not any(s.locator.cell in {"H3", "H4"} for defect in points(result) for s in defect.sources)
    assert {"H3", "H4"} <= {s.locator.cell for gap in gaps(result) for s in gap.sources}


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_blank_effect_has_no_authority_to_inherit_an_unmerged_cell(tmp_path):
    rows = [
        ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "探测\nDetect"],
        ["弯曲", "安全", "压力偏高", 5, 4, 4, 80, "自动防错"],
        [None, None, "定位偏移", 5, 4, 4, 80, "自动防错"],
        [None, None, "刀具磨损", 5, 4, 4, 80, "自动防错"],
    ]
    path = book(tmp_path / "risk.xlsx", "PFMEA", rows)
    workbook = load_workbook(path)
    workbook.active.merge_cells("B2:B3")
    workbook.save(path)
    workbook.close()
    result = compare_row_values(path)
    assert [{s.locator.cell for s in defect.sources} for defect in points(result)] == [{"B2", "D2"}, {"B2", "D3"}]
    assert [s.locator.cell for gap in gaps(result) if "本格空白" in gap.reason for s in gap.sources] == ["B4"]


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_unresolved_pfmea_descriptions_keep_their_own_sites_and_independent_defects(tmp_path):
    rows = [
        ["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "预防\nPrevent"],
        ["弯曲", "压力偏高", 5, 2, 4, 40, "见附件"],
        ["变形", "定位偏移", 5, 2, 4, 40, "见附件"],
        ["缺口", "刀具磨损", 5, 2, 4, 40, "作业指导书"],
    ]
    result = compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows))
    (defect,) = points(result)
    assert {s.locator.cell for s in defect.sources} == {"D4", "G4"}
    pending = [gap for gap in gaps(result) if gap.scope_label == "预防控制"]
    assert [[(s.locator.cell, s.excerpt) for s in gap.sources] for gap in pending] == [[("G2", "见附件")], [("G3", "见附件")]]
    assert any(gap.scope_label == "探测控制" and not gap.sources and "未能定位" in gap.reason for gap in gaps(result))


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_image_in_merged_prevention_field_is_not_evidence_of_absence(tmp_path):
    rows = [
        ["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "预防\nPrevent"],
        ["弯曲", "压力偏高", 5, 2, 4, 40, None],
        ["变形", "定位偏移", 5, 2, 4, 40, None],
    ]
    path = book(tmp_path / "risk.xlsx", "PFMEA", rows)
    workbook = load_workbook(path)
    workbook.active.merge_cells("G2:H2")
    workbook.save(path)
    workbook.close()
    _overlay(path, 7, 1)
    result = compare_row_values(path)
    (defect,) = points(result)
    assert {s.locator.cell for s in defect.sources} == {"D3", "G3"}
    assert [s.locator.cell for gap in gaps(result) if gap.scope_label == "预防控制" for s in gap.sources] == ["G2"]


def test_one_missing_score_does_not_cancel_severity_or_prevention_obligations(tmp_path):
    rows = [
        ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "预防\nPrevent", "建议措施", "责任人/目标完成日期"],
        ["变形", "安全", "偏移", 9, 2, None, 90, "作业指导书", None, None],
    ]
    found = points(compare_row_values(book(tmp_path / "risk.xlsx", "PFMEA", rows)))
    assert any(isinstance(p, TargetDefect) and p.source.locator.cell == "F2" for p in found)
    assert any(p.point_id.startswith("risk-action") and "S=9" in p.observation for p in found)
    assert any({"H2", "E2"} <= {site["cell"] for site in locs(p)} for p in found)
    assert not any(p.point_id.startswith("risk-product") for p in found)


def test_missing_classification_requires_fully_identified_header_not_a_table_lookup_miss(tmp_path):
    path = tmp_path / "no-class.xlsx"
    rows = [["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"], ["变形", "偏移", 5, 4, 6]]
    result = cover_by_identity_and_keys(book(path, "PFMEA", rows))
    missing, supply = points(result)
    assert missing.kind == "scope_defect" and missing.point_id.startswith("classification-column")
    assert [(s["sheet"], s["start"], s["end"]) for s in locs(missing)] == [("PFMEA", "A1", "E1")]
    assert supply.kind == "supply_defect" and supply.document == "特殊特性清单"
    rows[0].append("本厂缩写未确认")
    rows[1].append("△")
    result = cover_by_identity_and_keys(book(path, "PFMEA", rows))
    assert points(result) == (supply,)
    assert any("表头字段用途未确认" in gap.reason for gap in gaps(result))


def test_pfmea_classification_header_is_required_on_each_failure_table(tmp_path):
    header = ["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度"]
    values = ["变形", "偏移", 5, 4, 6]
    path = book(tmp_path / "forms.xlsx", "PFMEA", [[*header, "CLASS类别"], [*values, "SC"]])
    wb = load_workbook(path)
    continuation = wb.create_sheet("PFMEA 续表")
    continuation.append(header)
    continuation.append(values)
    wb.save(path)
    wb.close()
    missing, supply = points(cover_by_identity_and_keys(path))
    assert [(s["sheet"], s["start"], s["end"]) for s in locs(missing)] == [("PFMEA 续表", "A1", "E1")]
    assert supply.kind == "supply_defect"


def test_every_omission_survives_independent_missing_supply_and_partial_repairs(tmp_path):
    header = ["项目/功能", "要求", "潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "CLASS类别"]
    rows = [header, ["71#平行度5", "0.1", "超差", "夹持偏移", 5, 4, 6, "5"], ["72#垂直度5", "0.2", "超差", "夹持偏移", 5, 4, 6, None], ["73#位置度5", "0.3", "超差", "夹持偏移", 5, 4, 6, None]]
    path = tmp_path / "marks.xlsx"
    first, second, supply = points(cover_by_identity_and_keys(book(path, "PFMEA", rows)))
    assert [[loc["cell"] for loc in locs(p)] for p in (first, second)] == [["A3", "H3"], ["A4", "H4"]]
    assert supply.kind == "supply_defect"
    rows[2][-1] = "5"
    assert points(cover_by_identity_and_keys(book(path, "PFMEA", rows))) == (second, supply)
    rows[2][-1] = None
    _overlay(book(path, "PFMEA", rows), 7, 2)  # H3, zero-based anchor
    result = cover_by_identity_and_keys(path)
    assert points(result) == (second, supply)
    assert any("第3行" in gap.reason for gap in gaps(result))


def test_flow_nodes_read_only_numbered_steps_as_operations(tmp_path):
    # Only rows numbered with digits are read as operations; the points say so.
    rows = [["STP工序号", "加工", "检验", "过程描述\nProcess description"], ["OP10", "○", None, "进货检验"], ["OP20", "○", None, "压接"]]
    rows += [["30A", "○", None, "返工"], ["OP40", "○", None, "出货检验"], ["OP50", "○", None, "成品入库"], ["注释Notes", "○加工", "□检验"]]
    result = cover_groups(book(tmp_path / "op.xlsx", "过程流程图", rows))
    assert len(points(result)) == 4 and all(p.observation.startswith("流程图没有") for p in points(result))
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "返工"], ["见附页", "○", "进货检验"], ["30", "○", "出货检验"], ["40", "○", "成品入库"]]
    (point,) = points(cover_groups(book(tmp_path / "unread.xlsx", "过程流程图", rows)))
    assert point.point_id == "node:来料控制"
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "返工"], ["30", "○", "出货检验"], [None, "○", "成品入库"]]
    (point,) = points(cover_groups(book(tmp_path / "blank.xlsx", "过程流程图", rows)))
    assert point.point_id == "node:成品仓储与交付"


def test_a_pictured_history_sheet_keeps_the_citation_and_record_diagnosis_incomplete(tmp_path):
    from openpyxl.drawing.image import Image
    from PIL import Image as Picture

    picture = tmp_path / "history.png"
    Picture.new("RGB", (40, 20), "white").save(picture)
    path = tmp_path / "pictured.xlsx"
    workbook = Workbook()
    workbook.active.title = "记录"
    workbook.active.append(["版本号", "修改日期", "修改内容", "修改人"])
    workbook.create_sheet("变更履历").add_image(Image(picture), "B2")
    workbook.save(path)
    workbook.close()
    result = require_citation_and_record(path)
    assert result.status == "UNABLE"
    assert result.proof.proof_points() == tuple(gaps(result))
    assert any("嵌入图片" in gap.reason for gap in gaps(result))


def test_lesson_citation_names_only_the_rows_outside_the_failure_table(tmp_path):
    rows = [["过程FMEA"], ["零件号 P-401"], [], ["潜在失效模式", "潜在失效后果", "潜在失效原因", "严重度", "频度", "探测度", "RPN"]]
    rows += [["变形", "外观", "装夹", 5, 4, 3, 60], ["毛刺", "外观", "刀具", 5, 4, 3, 60], [], ["备注：无"]]
    citation = next(p for p in points(require_citation_and_record(book(tmp_path / "f.xlsx", "PFMEA A", rows))) if p.point_id.startswith("lesson-citation"))
    # The failure table body (rows 4～6) is not searched for a citation, so it is not named as searched.
    assert [(loc["start"], loc["end"]) for loc in locs(citation)] == [("A1", "G3"), ("A7", "G8")]


def test_flow_nodes_without_a_flow_sheet_claim_no_drawing_layer(tmp_path):
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image
    from PIL import Image as Picture

    path = book(tmp_path / "other.xlsx", "Flow", [["来料免检"], ["发运免检"], ["拟设置异常处理工序"]])
    Picture.new("RGB", (8, 8)).save(tmp_path / "mark.png")
    workbook = load_workbook(path)
    workbook.active.add_image(Image(tmp_path / "mark.png"), "C2")
    workbook.save(path)
    result = cover_groups(path)
    assert result.status == "UNABLE"
    assert [point.point_id for point in gaps(result)] == ["node-annotations"]


def test_flow_key_operation_cites_only_operation_rows(tmp_path):
    # Row 3 has no description: its K was never read, so it is not cited.
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "产品特性"], ["10", "○", "压接", None], [None, "K", None, None], ["20", "○", "装配", None], ["注释Notes", "K 关键工序"]]
    (point,) = points(require_marks_and_legend(book(tmp_path / "gap.xlsx", "过程流程图", rows)))
    assert [(s["start"], s["end"]) for s in locs(point)] == [("A2", "C2"), ("A4", "C4")]


def test_flow_table_symbol_conflict_names_the_lane_not_the_activity(tmp_path):
    rows = [["STP工序号", "加工", "过程描述\nProcess description", "检验"], ["10", "○", "压接", None], ["20", "□", "最终检验", "◇"], ["注释Notes", "○加工", "□检验"]]
    result = compare_symbols(book(tmp_path / "lane.xlsx", "过程流程图", rows))
    (conflict,) = [p for p in points(result) if p.point_id.startswith("activity-symbol")]
    assert conflict.observation == "“加工”栏中的工序用了不同符号：□、○" and "活动类别" not in result.suggestions
    # The lane right of the description was not read: the diagnosis is not complete.
    assert gaps(result)


def _book_with_shape(plain, path, anchor):
    import zipfile

    names = 'xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
    relationships = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(plain) as source, zipfile.ZipFile(path, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"</worksheet>", f'<drawing xmlns:r="{relationships}" r:id="rIdD"/></worksheet>'.encode())
            if item.filename == "[Content_Types].xml":
                data = data.replace(b"</Types>", b'<Override PartName="/xl/drawings/drawing1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/></Types>')
            target.writestr(item, data)
        link = f'<Relationship Id="rIdD" Type="{relationships}/drawing" Target="../drawings/drawing1.xml"/>'
        target.writestr("xl/worksheets/_rels/sheet1.xml.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{link}</Relationships>')
        target.writestr("xl/drawings/drawing1.xml", f"<xdr:wsDr {names}>{anchor}</xdr:wsDr>")


@pytest.mark.parametrize(("dash", "label", "geometry", "expected"), [("solid", "", "line", "NG"), ("dash", "", "line", "UNABLE"), ("solid", "K1", "line", "UNABLE"), ("solid", "", "", "UNABLE")])
def test_key_operation_distinguishes_plain_flow_lines_from_unread_marks(tmp_path, dash, label, geometry, expected, monkeypatch):
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.can_observe_images", lambda: False)
    from audit.checker_core import ProofChecker, proof_text_reader
    from audit.presets import preset_rule

    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "", "压接"], ["20", "", "装配"], ["注释Notes", "K1 关键工序"]]
    plain, path = book(tmp_path / "plain.xlsx", "过程流程图", rows), tmp_path / "mark.xlsx"

    def marker(kind, row):
        return f"<xdr:{kind}><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{row}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:{kind}>"

    body = f"<xdr:txBody><a:bodyPr/><a:p><a:r><a:t>{label}</a:t></a:r></a:p></xdr:txBody>" if label else ""
    geom = f'<a:prstGeom prst="{geometry}"/>' if geometry else ""
    shape = f'<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="1" name="mark"/><xdr:cNvSpPr/></xdr:nvSpPr><xdr:spPr>{geom}<a:ln><a:prstDash val="{dash}"/></a:ln></xdr:spPr>{body}</xdr:sp>'
    _book_with_shape(plain, path, f"<xdr:twoCellAnchor>{marker('from', 1)}{marker('to', 2)}{shape}<xdr:clientData/></xdr:twoCellAnchor>")
    result = require_marks_and_legend(path)
    assert result.status == expected
    rule = next(rule for rule in preset_rule("UAES", "U16").clauses if rule.id == "PFD:1")
    verified = ProofChecker.check_evidence(result.proof, target_version=path.name, allowed_versions=(path.name,), rule_text=rule.text, text_reader=proof_text_reader({path.name: path}))
    assert verified.ok, verified.errors
    if expected == "NG":
        (failure,) = points(result)
        assert failure.point_id.startswith("key-operation") and len(failure.sources) == 1
        source = failure.sources[0]
        assert (source.kind, source.locator.sheet, source.locator.start, source.locator.end) == ("visual", "过程流程图", "A2", "C3")
        assert gaps(result)
    else:
        assert all(point.kind == "unread_gap" for point in result.proof.proof_points())


def test_flow_nodes_unanchored_text_box_keeps_the_drawing_layer_unclaimed(tmp_path, monkeypatch):
    # The unlocated text box could itself be the required disposition annotation.
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"], ["30", "○", "成品入库"]]
    plain, path = book(tmp_path / "plain.xlsx", "过程流程图", rows), tmp_path / "box.xlsx"
    box = (
        '<xdr:sp><xdr:nvSpPr><xdr:cNvPr id="2" name="T"/><xdr:cNvSpPr txBox="1"/></xdr:nvSpPr><xdr:spPr><a:prstGeom prst="rect"/></xdr:spPr>'
        "<xdr:txBody><a:bodyPr/><a:p><a:r><a:t>不合格品隔离</a:t></a:r></a:p></xdr:txBody></xdr:sp>"
    )
    start = "<xdr:from><xdr:col>4</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>2</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
    anchor = f'<xdr:oneCellAnchor>{start}<xdr:ext cx="900000" cy="300000"/>{box}<xdr:clientData/></xdr:oneCellAnchor>'
    _book_with_shape(plain, path, anchor)

    def page(*_args, **_kwargs):
        with fitz.open() as document:
            document.new_page()
            return document.tobytes()

    monkeypatch.setattr("documents.excel.visual.render_xlsx_pdf", page)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", lambda **_: {"box": None, "fully_examined": True})
    result = cover_groups(path)
    assert result.status == "UNABLE" and not any(isinstance(p, ScopeDefect) for p in result.proof.proof_points())
    assert [point.point_id for point in gaps(result)] == ["node-annotations"]


def test_flow_cells_beyond_the_read_extent_are_not_said_read(tmp_path):
    # The numbered storage operation is outside the read extent.
    path = tmp_path / "long.xlsx"
    workbook = Workbook()
    ws = workbook.active
    ws.title = "过程流程图"
    for row in [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "出货检验"]]:
        ws.append(row)
    ws.cell(11000, 1, "30")
    ws.cell(11000, 3, "受控 成品入库")
    workbook.save(path)
    nodes = cover_groups(path)
    assert nodes.status == "UNABLE" and not any(isinstance(p, ScopeDefect) for p in nodes.proof.proof_points())
    assert gaps(nodes)
    for source in nodes.evidence.sources:
        for field in ("cell", "start", "end"):
            address = getattr(source.locator, field, None)
            if address:
                assert int(address.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")) <= 10000
    assert "各工作表前10000行、前10000列的单元格" in nodes.suggestions and "已读完" not in nodes.suggestions


def test_flow_legend_beyond_the_read_extent_is_not_said_absent(tmp_path):
    # A legend past row 10000 is not scanned: the missing legend is said of the extent read only.
    path = tmp_path / "long.xlsx"
    workbook = Workbook()
    ws = workbook.active
    ws.title = "过程流程图"
    for row in [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "压接"], ["20", "○", "最终检验"]]:
        ws.append(row)
    ws.cell(10050, 1, "○加工")
    workbook.save(path)
    result = compare_symbols(path)
    assert result.status == "NG" and "流程图工作表“过程流程图”前10000行、前10000列内工序行以外的单元格中未读到符号图例" in result.suggestions


def test_flow_pdf_legend_is_said_of_the_converted_table(tmp_path, monkeypatch):
    from audit.checker_lib.uaes.flowchart import FlowChart

    # A PDF has no sheet or cells: the missing legend is said of the converted table, text printed outside it unread.
    monkeypatch.setattr(FlowChart, "pdf", property(lambda self: True))
    monkeypatch.setattr(FlowChart, "has_pictures", lambda self: False)
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "压接"], ["20", "○", "最终检验"]]
    result = compare_symbols(book(tmp_path / "p.xlsx", "过程流程图", rows))
    assert result.status == "NG" and "原件转换出的表格工序行以外未读到符号图例（表格外印刷的文字未读）" in result.suggestions
    assert "工作表" not in result.suggestions.split("；")[0]


def test_flow_nodes_say_what_was_read_for_them(tmp_path):
    # Without an operation table node names in cells count only as declarations: no operation or annotation is said absent.
    rows = [["序", "内容"], ["10", "进货检验"], ["20", "出货检验"], ["30", "返工"], ["40", "成品入库"]]
    result = cover_groups(book(tmp_path / "flat.xlsx", "Flow", rows))
    assert result.status == "UNABLE"
    assert [point.point_id for point in gaps(result)] == ["unlocated-operations"]
    # With a table, incoming control is read from operation rows only: the note under the table is no operation.
    head = ["STP工序号", "加工", "过程描述\nProcess description"]
    rows = [head, ["10", "○", "压接"], ["20", "○", "返工"], ["30", "○", "出货检验"], ["40", "○", "成品入库"], ["备注", "原材料由来料检验确认"]]
    result = cover_groups(book(tmp_path / "table.xlsx", "过程流程图", rows))
    (point,) = points(result)
    assert point.observation == "流程图没有来料控制工序（进货检验、来料接收、原材料入库检验都没有），也没有写明免检、直送上线或供方自检"
    # Written declarations elsewhere on the sheet could satisfy the same node.
    assert [loc["start"] + ":" + loc["end"] for loc in locs(point)] == ["A1:C6"]
    assert not gaps(result)
    # "报废处理" is no whole disposition phrase: the row is said not recognised, not absent.
    rows = [head, ["10", "○", "进货检验"], ["20", "○", "报废处理"], ["30", "○", "出货检验"], ["40", "○", "成品入库"]]
    (point,) = points(cover_groups(book(tmp_path / "scrap.xlsx", "过程流程图", rows)))
    assert point.observation.startswith("流程图没有异常处理工序或不合格分支") and "书面说明" not in point.observation


@pytest.mark.parametrize(("disposition", "expected"), [("返工", "PASS"), ("压接", "UNABLE")])
def test_a_second_unbound_table_only_matters_for_an_unproved_node(tmp_path, disposition, expected):
    path = tmp_path / "two.xlsx"
    workbook = Workbook()
    ws = workbook.active
    ws.title = "过程流程图"
    for row in [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", disposition], ["30", "○", "出货检验"], ["40", "○", "成品入库"]]:
        ws.append(row)
    other = workbook.create_sheet("过程流程图2")
    for row in [["序", "内容"], ["40", "成品入库"]]:
        other.append(row)
    workbook.save(path)
    result = cover_groups(path)
    assert result.status == expected
    assert not any(isinstance(point, ScopeDefect) for point in result.proof.proof_points())


def test_flow_unread_sheet_is_no_witness_of_the_whole_chart(tmp_path):
    from openpyxl import Workbook

    path = tmp_path / "two.xlsx"
    workbook = Workbook()
    ws = workbook.active
    ws.title = "过程流程图"
    for row in [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "压接"]]:
        ws.append(row)
    workbook.create_sheet("过程流程图2").append(["说明"])
    workbook.save(path)
    result = compare_symbols(path)
    assert result.status == "UNABLE" and "全图未定位检验类活动" not in result.suggestions
    assert "图片或图形" not in result.suggestions and "有流程图工作表或图例未读全" in result.suggestions
    # A legend whose one symbol has two meanings leaves the sheet's operations unread: no "whole chart" is said.
    rows = [["STP工序号", "加工", "过程描述\nProcess description"], ["10", "○", "进货检验"], ["20", "○", "压接"], ["注释Notes", "○ 加工"], [None, "○ 检验"]]
    result = compare_symbols(book(tmp_path / "clash.xlsx", "过程流程图", rows))
    assert result.status == "UNABLE" and "全图未定位检验类活动" not in result.suggestions


def _symbol_page(*operations, legend_read=True):
    from audit.checker_lib.uaes.process_flow import OperationRegion, SymbolPage

    fields = {"bbox": [0, 0, 10, 10], "activity_label": "", "marks_fully_examined": True}
    ops = [OperationRegion(quote=f"{step} {desc}", step=step, description=desc, marks=marks, form=form, **fields) for step, desc, marks, form in operations]
    return SymbolPage(operations_fully_examined=True, legend_fully_examined=legend_read, operations=ops, legend=[], standard_references=[])


class _PageRead:
    def __init__(self, pages, native=None):
        from types import SimpleNamespace

        self._pages, self._native = pages, native or {}
        self.doc = SimpleNamespace(file_version_id="v1")
        self.facts = SimpleNamespace(reads=SimpleNamespace(sources=[], include=self._include))

    def _include(self, sources):
        self.facts.reads.sources.extend(sources)

    def native_symbols(self):
        return self._native

    def symbol_pages(self):
        yield from self._pages()


def test_flow_page_symbols_keep_every_unmarked_operation_across_pages():
    from audit.kernel.process_flow import compare_page_observations

    def pages():
        from audit.tools.read import evidence_source

        page = _symbol_page(("10", "压接", [], "plain_text"), ("20", "装配", [], "plain_text"))
        # A rotated page locates each operation by the page only: both share one locator.
        for op in page.operations:
            op._site = evidence_source("v1", {"kind": "pdf_page", "page": 1}, op.quote)
        yield page, "第1页"
        later = _symbol_page(("30", "包装", [], "plain_text"))
        later.operations[0]._site = evidence_source("v1", {"kind": "pdf_page", "page": 2}, later.operations[0].quote)
        yield later, "第2页"

    result = compare_page_observations(_PageRead(pages))
    assert result.status == "NG"
    defects = [point for point in points(result) if isinstance(point, ScopeDefect)]
    assert len({point.point_id for point in defects}) == 3
    assert sorted(point.sources[0].locator.page for point in defects) == [1, 1, 2]
    rule = next(row for row in preset_rule("UAES", "U16").clauses if row.id == "PFD:2")
    verified = ProofChecker.check_evidence(result, target_version="v1", allowed_versions={"v1"}, rule_text=rule.text)
    assert verified.ok, verified.errors


def test_flow_page_tick_without_symbol_is_said_as_read():
    from audit.kernel.process_flow import compare_page_observations

    def pages():
        from audit.tools.read import evidence_source

        page = _symbol_page(("10", "装配", [], "checked_lane"))
        page.operations[0]._site = evidence_source("v1", {"kind": "pdf_page", "page": 1}, page.operations[0].quote)
        yield page, "第1页"

    result = compare_page_observations(_PageRead(pages))
    (tick,) = points(result)
    assert isinstance(tick, ScopeDefect) and tick.point_id.startswith("operation-symbol:10")
    assert locs(tick) == [{"kind": "pdf_page", "page": 1, "file_version_id": "v1"}]
    assert tick.sources[0].excerpt == "10 装配"
    assert gaps(result) and "本工序有勾选或连线，但看不出所勾或所连的分类符号" in result.derive_reason()


def test_flow_page_tick_without_symbol_keeps_reading_for_a_located_failure():
    from audit.kernel.process_flow import compare_page_observations

    def pages():
        from audit.tools.read import evidence_source

        yield _symbol_page(("10", "装配", [], "checked_lane")), "第1页"
        page = _symbol_page(("50", "包装", [], "plain_text"))
        page.operations[0]._site = evidence_source("v1", {"kind": "pdf_page", "page": 2}, page.operations[0].quote)
        yield page, "第2页"

    # An unread tick proves nothing to fix: the next page is read and its unmarked operation is located.
    result = compare_page_observations(_PageRead(pages))
    assert result.status == "NG"
    assert [p.point_id.rsplit(":", 1)[0] for p in points(result)] == ["operation-symbol:50"]


def test_flow_page_repeated_mark_is_one_point():
    from audit.checker_lib.uaes.process_flow import DefinitionRegion
    from audit.kernel.process_flow import compare_page_observations

    def pages():
        page = _symbol_page(("10", "车削", ["○"], "glyph"), ("30", "装配", ["Z", "Z"], "glyph"))
        page.legend = [DefinitionRegion(bbox=[0, 0, 1, 1], quote="○ 加工", mark="○", glyph="○", activity="加工")]
        yield page, "第1页"

    result = compare_page_observations(_PageRead(pages))
    assert result.status == "NG" and result.derive_reason().count("标注的“Z”") == 1


def test_flow_page_legend_completed_from_the_text_layer_has_no_page_scope():
    from audit.kernel.process_flow import compare_page_observations

    def pages():
        yield _symbol_page(("10", "压接", ["○"], "glyph"), ("20", "最终检验", ["□"], "glyph"), ("30", "装配", ["P"], "classification_code"), legend_read=False), "第1页"

    # The model did not read the legend; the text layer did. "P" is undefined, but no page witnesses the legend read.
    result = compare_page_observations(_PageRead(pages, {1: ({}, {"○": "加工", "□": "检验"})}))
    (undefined,) = points(result)
    assert isinstance(undefined, ScopeDefect) and undefined.point_id.startswith("undefined-symbol:P:30")
    assert all(isinstance(source.locator, FileSpan) for source in undefined.sources)
    assert any("没有与原页区域绑定" in gap.reason for gap in gaps(result))
    assert "完整图例" not in result.derive_reason() and "在已读图例中未见定义" in result.derive_reason()


def test_flow_page_undefined_symbol_leaves_the_diagnosis_open():
    from audit.checker_lib.uaes.process_flow import DefinitionRegion
    from audit.kernel.process_flow import compare_page_observations

    def pages():
        page = _symbol_page(("10", "车削", ["☆"], "glyph"), ("20", "铣削", ["○"], "glyph"), ("30", "最终检验", ["△"], "glyph"))
        from audit.tools.read import evidence_source

        page.legend = [DefinitionRegion(bbox=[0, 0, 1, 1], quote=f"{mark} {name}", mark=mark, glyph=mark, activity=name) for mark, name in (("○", "加工"), ("△", "检验"))]
        for op in page.operations:
            op._site = evidence_source("v1", {"kind": "pdf_page", "page": 1}, op.quote)
        page._legend_scope = evidence_source("v1", {"kind": "pdf_page", "page": 1}, "图例")
        yield page, "第1页"

    # The undefined "☆" is not compared for item 3: once defined it may still differ from another processing symbol.
    result = compare_page_observations(_PageRead(pages))
    assert result.status == "NG" and [p.point_id.rsplit(":", 1)[0] for p in points(result)] == ["undefined-symbol:☆:10"]
    assert gaps(result)


def test_flow_symbols_say_only_the_lanes_compared(tmp_path, monkeypatch):
    from audit.checker_lib.uaes.flowchart import Drawing, FlowChart

    # "操作" is no fixed activity name: its lane is not compared, so the pass does not say the lanes agree.
    rows = [["STP工序号", "操作", "检验", "过程描述\nProcess description"], ["10", "○", None, "压接"], ["20", "□", None, "转运"], ["30", None, "◇", "最终检验"]]
    rows.append(["注释Notes", "○加工", "□搬运", "◇检验"])
    result = compare_symbols(book(tmp_path / "op.xlsx", "过程流程图", rows))
    assert result.status == "PASS" and "符号一致" not in result.suggestions
    # Empty graphic lanes are not said to hold codes.
    rows = [["STP工序号", "加工", "检验", "过程描述\nProcess description", "过程分类代码"], ["10", None, None, "装配", "J"], ["20", None, None, "最终检验", "Q"], ["注释Notes", "J=加工；Q=检验"]]
    (point,) = points(compare_symbols(book(tmp_path / "codes.xlsx", "过程流程图", rows)))
    assert point.observation == "“过程分类代码”栏只写了“J”、“Q”，标代码的工序行的“加工”“检验”栏没有图形符号"
    # What the code column holds is not called "no graphic symbol": only where the classification was written is said.
    assert "不算标准化" not in point.requirement + (point.observation or "")
    # A connector line over a lane is not read: only the lane's cells are said empty.
    monkeypatch.setattr(FlowChart, "drawings", lambda self: [Drawing((2, 2, 3, 2), True)])
    rows = [["STP工序号", "加工", "检验", "过程描述\nProcess description"], ["10", "○", None, "压接"], ["20", None, None, "装配"], ["30", None, "◇", "最终检验"], ["注释Notes", "○加工", "◇检验"]]
    (point,) = [p for p in points(compare_symbols(book(tmp_path / "line.xlsx", "过程流程图", rows))) if p.point_id.startswith("operation-symbol")]
    assert point.observation == "本工序的“加工”“检验”栏单元格中没有过程分类符号"


def test_flow_key_operation_names_a_code_lane_left_of_the_step(tmp_path):
    rows = [["过程分类代码", "STP工序号", "加工", "过程描述\nProcess description"], ["J", "10", "○", "压接"], ["J", "20", "○", "装配"], ["注释Notes", "○加工"]]
    (point,) = [p for p in points(require_marks_and_legend(book(tmp_path / "left.xlsx", "过程流程图", rows))) if p.point_id.startswith("key-operation")]
    assert [(s["start"], s["end"]) for s in locs(point)] == [("A2", "D3")] and "“过程分类代码”栏" in point.observation


@pytest.mark.parametrize(("links", "expected"), [([(1, 2), (2, 3)], "PASS"), ([(1, 3)], "NG")])
def test_adjacent_operations_need_their_own_connector(tmp_path, links, expected):
    from audit.checkers.li.L11.checker import clause_6
    from documents.original import Original

    plain = book(
        tmp_path / "plain.xlsx",
        "过程流程图",
        [
            ["工序名称", "制造", "运输", "存储", "检验", "返工", "报废"],
            ["装配", "○"],
            ["运输", None, "△"],
            ["存储", None, None, "◇"],
        ],
    )

    def marker(tag, coord):
        return f"<xdr:{tag}><xdr:col>{coord}</xdr:col><xdr:colOff>295275</xdr:colOff><xdr:row>{coord}</xdr:row><xdr:rowOff>95250</xdr:rowOff></xdr:{tag}>"

    path = tmp_path / "flow.xlsx"
    anchors = []
    for i, (start, end) in enumerate(links, 1):
        line = f'<xdr:cxnSp><xdr:nvCxnSpPr><xdr:cNvPr id="{i}" name="line"/><xdr:cNvCxnSpPr/></xdr:nvCxnSpPr><xdr:spPr><a:prstGeom prst="line"/></xdr:spPr></xdr:cxnSp>'
        anchors.append(f"<xdr:twoCellAnchor>{marker('from', start)}{marker('to', end)}{line}<xdr:clientData/></xdr:twoCellAnchor>")
    _book_with_shape(plain, path, "".join(anchors))
    result = clause_6(Original("target", path), GroupContextInput())
    assert result.status == expected

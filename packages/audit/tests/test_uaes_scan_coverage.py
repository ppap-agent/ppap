"""A readable copy must not turn a partial scan into proof that an optional table is absent."""

from types import SimpleNamespace

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U05.checker import clause_1
from audit.checkers.uaes.U07.checker import compare_row_values
from audit.checkers.uaes.U12.checker import required_record_fields
from audit.contracts import GroupContextInput
from audit.engine.runtime import bind_runtime
from audit.presets import preset_rule
from audit.proofs import Undetermined, Violated
from audit.tools import scan_transcription as scan
from documents.conversion import convert_pdf_to_excel_auto
from documents.original import Original


def observation(columns, rows):
    return {"title": None, "header": [], "tables": [{"title": None, "columns": columns, "rows": rows}]}


def check_scan(tmp_path, clause, kind, identifier, first, second, *, stacked=False, nested=False, broken=False, detail=None):
    source = tmp_path / "study.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        if stacked:
            with fitz.open() as native:
                panel = native.new_page(width=595, height=400)
                for x in range(10, 571, 70):
                    if nested and x == 220:
                        panel.draw_line((x, 20), (x, 160))
                        panel.draw_line((x, 230), (x, 370))
                    else:
                        panel.draw_line((x, 20), (x, 370))
                for y in range(20, 371, 70):
                    if nested and y == 90:
                        panel.draw_line((290, y), (430, y))
                    elif broken and y in (90, 230):
                        x = 150 if y == 90 else 360
                        panel.draw_line((10, y), (x, y))
                        panel.draw_line((x + 70, y), (570, y))
                    else:
                        panel.draw_line((10, y), (570, y))
                for y in (0, 440):
                    page.insert_image((0, y, 595, y + 400), stream=panel.get_pixmap(dpi=150).tobytes("png"))
        else:
            page.insert_image(page.rect, stream=page.get_pixmap().tobytes("png"))
        pdf.save(source)

    copy = tmp_path / "copy.pdf"
    with fitz.open(source) as pdf:
        grids = scan.ruled_grids(pdf[0], 0, scan._render(pdf, 0, 150, 0)) if stacked else ()
        pair = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(first, second), grids=grids)
        manifest = scan._draw_scans(pdf, copy, {1: pair}, {}, {})
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    if detail:
        runtime.read_ocr_visual_facts = detail
    group = GroupContextInput()
    with bind_runtime(runtime):
        proof = clause(Original("study", source), group).proof
    copy.unlink()
    rule = next(c.text for c in preset_rule("UAES", kind).clauses if c.id == identifier)
    assert ProofChecker.verify_clause_proof(
        proof,
        target_version="study",
        allowed_versions={"study"},
        rule_text=rule,
        text_reader=proof_text_reader({"study": source}, group=group),
        field_criteria=clause.criteria_at(group.audit_at),
    ).ok
    return proof


@pytest.mark.parametrize("detail", ["11", "1", None])
def test_stacked_pfmea_binds_each_score_to_its_own_panel_and_distinguishes_revised_scores(tmp_path, detail):
    def reading(second):
        labels = (
            ["失效模式", "失效起因", "严重度", "频度", "探测度", "RPN", "采取的措施", "严重度"] if second else ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Action Taken", "Sev"]
        )
        blank = [""] * 8
        top = observation(blank, [labels, ["A", "B", "11", "5", "8", "440", "", ""], *[blank] * 4])
        bottom = observation(blank, [[*labels[:2], "O" if second else "S", *labels[3:]], ["C", "D", "6", "5", "8" if second else "9", "240", "", "12"], *[blank] * 4])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    proof = check_scan(tmp_path, compare_row_values, "U07", "PFMEA:2", reading(False), reading(True), stacked=True, detail=lambda **kwargs: {"text": detail})
    assert any(check.field == "初始O" and check.locator.region[1] > 440 for check in proof.target_checks)
    if detail != "11":
        assert not any(isinstance(point, Violated) for point in proof.outcomes)
        assert any(isinstance(point, Undetermined) and point.gap.point_id.endswith("/score-S") for point in proof.outcomes)
        return
    (defect,) = (point.defect for point in proof.outcomes if isinstance(point, Violated))
    assert defect.actual == "11" and defect.source.kind == "visual"
    assert defect.source.locator.page == 1 and defect.source.locator.region == pytest.approx((150, 90, 220, 160), abs=1.5)
    assert any(isinstance(point, Undetermined) for point in proof.outcomes)


def test_printed_high_risk_requires_action_even_when_product_is_unreadable(tmp_path):
    def panel(field, high, medium, second):
        blank = [""] * 8
        header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", field, "Recommended Action", "Action Taken"]
        return observation(
            blank,
            [
                header,
                ["A", "B", None, "2", "9", high, "なし: None" if second else "なし None", ""],
                ["C", "D", None, "2", "9", high, "增加防错工装" if second else "无", ""],
                ["E", "F", None, "2", "9", medium, "无", ""],
                blank,
                blank,
            ],
        )

    def reading(second):
        top = panel("RPN", "126", "100", second)
        bottom = panel("AP", "H", "M", second)
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    proof = check_scan(tmp_path, compare_row_values, "U07", "PFMEA:2", reading(False), reading(True), stacked=True)
    defects = [point.defect for point in proof.outcomes if isinstance(point, Violated)]
    assert [defect.sources[0].excerpt for defect in defects] == ["126", "H"]
    assert all("无措施" in defect.observation for defect in defects)
    assert any(isinstance(point, Undetermined) and point.gap.point_id.endswith("/score-S") for point in proof.outcomes)
    assert any(isinstance(point, Undetermined) and point.gap.point_id.endswith("/建议措施") for point in proof.outcomes)


def test_fragmentary_rating_heading_requires_an_independent_full_role_in_that_cell(tmp_path):
    def reading(top, bottom):
        def panel(labels):
            blank = [""] * 8
            header = ["Failure Mode", "Potential Cause", *labels, "RPN", "Action Taken", "Sev"]
            return observation(blank, [header, ["A", "B", "5", "2", "5", "50", "", ""], *[blank] * 4])

        first = panel(top)
        return {**first, "tables": [*first["tables"], *panel(bottom)["tables"]]}

    first = reading(["■S■", "発生度", "検出度"], ["影響度", "■O■", "■D■"])
    second = reading(["Severity", "■O■", "■D■"], ["Sev", "■O■", "Occurrence"])
    proof = check_scan(tmp_path, compare_row_values, "U07", "PFMEA:2", first, second, stacked=True)
    assert {c.field for c in proof.target_checks if c.locator.region[1] < 440} == {"初始S", "初始O", "初始D"}
    assert [c.field for c in proof.target_checks if c.locator.region[1] > 440] == ["初始S"]


def test_control_subheading_and_unsplit_rating_cells_cannot_become_score_targets(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Process Controls", None, "RPN", "Action Taken"]
    subheaders = ["", "", "", "", "Detection", None, "", ""]
    disputed = ["A", "B", None, "", "11", None, "240", ""]
    legible = ["C", "D", "11", "5", "12", None, "240", ""]
    panel = observation(blank, [header, subheaders, disputed, legible, blank, blank])
    reading = {**panel, "tables": [*panel["tables"], *panel["tables"]]}
    proof = check_scan(tmp_path, compare_row_values, "U07", "PFMEA:2", reading, reading, stacked=True, nested=True, detail=lambda **kwargs: {"text": "11"})
    assert {check.field for check in proof.target_checks} == {"初始S", "初始O"}
    assert len(proof.target_checks) == 4
    defects = [point.defect for point in proof.outcomes if isinstance(point, Violated)]
    assert [defect.actual for defect in defects] == ["11", "11"]
    assert any(isinstance(point, Undetermined) and "严重度" in point.gap.reason for point in proof.outcomes)


@pytest.mark.parametrize("cells", [("81", "4", "4", "5"), (None,), ("81", "9")], ids=["confirmed", "obscured-product", "disputed-factor"])
def test_missing_scan_dividers_do_not_lend_a_heading_or_another_rows_risk_value(tmp_path, cells):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Action Taken", "Sev"]
    top = observation(
        blank,
        [
            labels,
            ["A", "B", "", "4", "5", "80", "", ""],  # Severity still shares the header.
            ["C", "D", "5", "4", "5", "100", "", ""],
            ["E", "F", "4", "4", "5", "", "", ""],  # RPN shares the preceding row.
            ["G", "H", "4", "4", "5", "81", "", ""],  # Own RPN contradicts the scores.
            blank,
        ],
    )
    bottom = observation(blank, [labels, blank, blank, blank, blank, blank])
    reading = {**top, "tables": [*top["tables"], *bottom["tables"]]}
    detail = iter(cells)
    proof = check_scan(tmp_path, compare_row_values, "U07", "PFMEA:2", reading, reading, stacked=True, broken=True, detail=lambda **kwargs: {"text": next(detail)})
    defects = [point.defect for point in proof.outcomes if isinstance(point, Violated)]
    if len(cells) == 4:
        assert [defect.sources[0].excerpt for defect in defects] == ["81"]
    else:
        assert not defects
        assert any(isinstance(point, Undetermined) and "第6行" in point.gap.reason and "RPN" in point.gap.reason for point in proof.outcomes)
    assert {check.field for check in proof.target_checks if 89 <= check.locator.region[1] < 159} == {"初始O", "初始D"}
    assert any(isinstance(point, Undetermined) and "RPN" in point.gap.reason for point in proof.outcomes)


@pytest.mark.parametrize("partial", [True, False])
def test_unconfirmed_plan_columns_cannot_prove_the_plan_is_absent(tmp_path, partial):
    index = observation(["序号"], [["1"], ["2"]])
    plan = observation(["序号", "量具名称", "特性名称"], [["1", "卡尺", "孔深"], ["2", "量规", "内径"]])
    proof = check_scan(tmp_path, clause_1, "U05", "MSA:1", plan if partial else index, index)
    assert proof.status == ("UNABLE" if partial else "NA")
    if partial:
        assert "第1页" in proof.derive_reason()


def test_partial_headers_do_not_prove_required_characteristic_columns_missing(tmp_path):
    index = observation(["序号"], [["1"], ["2"]])
    features = observation(["序号", "产品特性", "特性值", "特性类别"], [["1", "长度", "10", "SC"], ["2", "高度", "20", "SC"]])
    proof = check_scan(tmp_path, required_record_fields, "U12", "SCL:2", index, features)
    assert proof.status == "UNABLE" and "第1页" in proof.derive_reason()


def test_unconfirmed_second_row_keeps_the_first_rows_proven_missing_gauge_id(tmp_path):
    columns = ["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"]
    rows = [["1", "AB-4", "卡尺", "", "长度", "GR&R"], ["2", "AB-4", "量规", "G2", "孔径", "GR&R"]]
    proof = check_scan(tmp_path, clause_1, "U05", "MSA:1", observation(columns, rows), observation(columns, rows[:1]))
    assert proof.status == "NG"
    (defect,) = (point.defect for point in proof.outcomes if isinstance(point, Violated))
    assert "量具编号" in defect.observation and "第1页" in defect.observation
    assert any(isinstance(point, Undetermined) for point in proof.outcomes)

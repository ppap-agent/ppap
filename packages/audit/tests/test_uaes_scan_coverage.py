"""A readable copy must not turn a partial scan into proof that an optional table is absent."""

from types import SimpleNamespace

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U05.checker import clause_1
from audit.checkers.uaes.U07.checker import compare_row_values
from audit.checkers.uaes.U12.checker import required_record_fields
from audit.clauses import inspect_original, scan_survey_scope, survey_delta, verify_plan
from audit.contracts import GroupContextInput
from audit.engine.runtime import bind_runtime
from audit.models import PdfPage
from audit.presets import preset_clause_text
from audit.proofs import ClauseProof, Met, ReadFailure, Undetermined, Violated
from audit.tools import scan_transcription as scan
from documents.ai import AIError
from documents.conversion import convert_pdf_to_excel_auto
from documents.model_calls import current_scope
from documents.original import Original


def observation(columns, rows):
    return {"title": None, "header": [], "tables": [{"title": None, "columns": columns, "rows": rows}]}


def printed_row(row, values):
    return {"cells": [{"row": row, "column": c, "text": text} for c, text in values.items()]}


def pfmea_review_inputs(tmp_path):
    doc = Original("study", tmp_path / "study.pdf")
    group = GroupContextInput()
    return compare_row_values.criteria_at(group.audit_at), doc, group, preset_clause_text("UAES", compare_row_values.identifier)


def check_scan(tmp_path, clause, first, second, *, stacked=False, nested=False, broken=False, detail=None, watermark=False, masks=False, stripe=False, printed_score=None, missed=()):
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
                if stripe:
                    panel.insert_text((300, 108), "None")
                    panel.draw_rect((294, 133, 355, 142), fill=(0, 0, 0))
                if masks:
                    panel.draw_rect((366, 169, 424, 286), fill=(0, 0, 0))
                    panel.draw_rect((366, 307, 424, 363), fill=(0, 0, 0))
                if watermark:
                    panel.draw_line((226, 103), (265, 141), color=(0.8, 0.3, 0.3), width=7)
                if printed_score:
                    panel.insert_text((242, 125), printed_score)
                for y in (0, 440):
                    page.insert_image((0, y, 595, y + 400), stream=panel.get_pixmap(dpi=150).tobytes("png"))
        else:
            page.insert_image(page.rect, stream=page.get_pixmap().tobytes("png"))
        pdf.save(source)

    copy = tmp_path / "copy.pdf"
    with fitz.open(source) as pdf:
        grids = scan.ruled_grids(pdf[0], 0, scan._render(pdf, 0, 150, 0)) if stacked else ()
        pair = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(first, second), grids=grids, missed=missed)
        failed = {1: "model_failed:" + missed[0].failure.value} if missed else {}
        manifest = scan._draw_scans(pdf, copy, {1: pair}, failed, {})
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    if detail:
        runtime.read_ocr_visual_facts = detail
    group = GroupContextInput()
    with bind_runtime(runtime):
        proof = clause(Original("study", source), group).proof
    copy.unlink()
    rule = preset_clause_text("UAES", clause.identifier)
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

    proof = check_scan(tmp_path, compare_row_values, reading(False), reading(True), stacked=True, detail=lambda **kwargs: {"text": detail})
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

    proof = check_scan(tmp_path, compare_row_values, reading(False), reading(True), stacked=True)
    defects = [point.defect for point in proof.outcomes if isinstance(point, Violated)]
    assert [defect.sources[0].excerpt for defect in defects] == ["126", "H"]
    assert all("无措施" in defect.observation for defect in defects)
    owner_gaps = [point.gap for point in proof.outcomes if isinstance(point, Undetermined) and point.gap.point_id.endswith("/责任人")]
    assert owner_gaps and all([s.locator for s in gap.sources] == [scan.PdfPage(page=1)] for gap in owner_gaps)
    assert any(isinstance(point, Undetermined) and point.gap.point_id.endswith("/score-S") for point in proof.outcomes)
    assert any(isinstance(point, Undetermined) and point.gap.point_id.endswith("/建议措施") for point in proof.outcomes)


@pytest.mark.parametrize("confirmed", [True, False])
def test_one_mask_across_rows_is_not_proof_of_two_missing_actions(tmp_path, confirmed):
    blank = [""] * 8
    # The sixth column lacks a divider between the second and third detail rows.
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "Recommended Action", "RPN", "Action Taken"]
    rows = [labels, blank, ["A", "B", "9", "2", "5", "■", "90", ""], ["C", "D", "9", "2", "5", "", "90", ""], ["E", "F", "9", "2", "5", "■", "90", ""], blank]
    a = observation(blank, rows)
    b = observation(blank, [labels, *[blank] * 5])
    sample = {**a, "tables": [*a["tables"], *b["tables"]]}

    def context(**kwargs):
        # Only the isolated block can be confirmed as an unfilled field.
        return {"cells": [{"row": 6, "column": 6, "text": "■" if confirmed else None}]}

    proof = check_scan(tmp_path, compare_row_values, sample, sample, stacked=True, broken=True, detail=context, masks=True)
    defects = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    if confirmed:
        assert len(defects) == 1 and "遮挡" in defects[0].observation and "未填" in defects[0].observation
        assert "写的是" not in defects[0].observation
    else:
        assert not defects
    gaps = [out.gap for out in proof.outcomes if isinstance(out, Undetermined) and out.gap.point_id.endswith("/建议措施")]
    assert len(gaps) == (2 if confirmed else 3)
    assert all("遮挡" in gap.reason and gap.failure is None for gap in gaps)


@pytest.mark.parametrize("first", ["None", None])
def test_obscured_control_does_not_prove_absence_or_erase_another_row(tmp_path, first):
    blank = [""] * 8
    labels = ["Failure Mode", "Sev", "Occ", "Det", "Current Process Controls Detection", "RPN", "Recommendation", "Action Taken"]

    def sample(text):
        rows = [labels, ["A", "7", "2", "3", text, "42", "", ""], ["B", "8", "2", "4", "None", "64", "", ""], *[blank] * 3]
        top = observation(blank, rows)
        bottom = observation(blank, [labels, *[blank] * 5])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    def detail(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": "4"}
        return {"cells": []}

    proof = check_scan(tmp_path, compare_row_values, sample(first), sample("None"), stacked=True, detail=detail, stripe=True)
    controls = [out.defect for out in proof.outcomes if isinstance(out, Violated) and "无探测措施" in out.defect.observation]
    assert len(controls) == 1 and {s.excerpt for s in controls[0].sources} == {"4", "None"}
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/探测控制") and "遮挡" in out.gap.reason and out.gap.failure is None for out in proof.outcomes)


@pytest.mark.parametrize("observed", ["5", "8", None])
def test_a_control_conflict_challenges_its_own_score_before_any_dependent_proof(tmp_path, observed):
    blank = [""] * 8
    labels = ["Failure Mode", "Sev", "Occ", "Det", "Current Process Controls Detection", "RPN", "Recommendation", "Action Taken"]
    rows = [labels, ["A", "4", "3", "5", "None", None, "", ""], ["B", "3", "2", "6", "None", "36", "", ""], *[blank] * 3]
    top = observation(blank, rows)
    bottom = observation(blank, [labels, *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *bottom["tables"]]}

    closeups = iter([observed, "6"])

    def inspect(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": next(closeups)}
        return {"cells": []}

    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, detail=inspect)
    defects = [out.defect for out in proof.outcomes if isinstance(out, Violated) and "无探测措施" in out.defect.observation]
    assert any("D=6" in defect.observation for defect in defects)
    assert any("D=5" in defect.observation for defect in defects) == (observed == "5")
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-D") for out in proof.outcomes) == (observed != "5")


def test_a_disputed_outlier_does_not_hide_an_impossible_product(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
    top = observation(blank, [header, ["A", "B", "2", "2", "0", "51", "", ""], *[blank] * 4])
    other = observation(blank, [header, *[blank] * 5])
    sample = {**top, "tables": [*top["tables"], *other["tables"]]}
    observations = iter(["9", "51", "2", "2"])

    def observe(*, response_schema, **kwargs):
        return {"text": next(observations)} if response_schema["schema"]["title"] == "_CellText" else printed_row(3, {3: "2", 4: "2", 6: "51"})

    proof = check_scan(tmp_path, compare_row_values, sample, sample, stacked=True, detail=observe)
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-D") for out in proof.outcomes)
    (issue,) = (out.defect for out in proof.outcomes if isinstance(out, Violated))
    assert issue.point_id.startswith("risk-product")
    assert sorted(site.excerpt for site in issue.sources) == ["2", "2", "51"]


@pytest.mark.parametrize("top_read", ["5", None, "timeout"])
def test_product_conflict_requires_its_own_table_and_preserves_independent_actions(tmp_path, top_read):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommended Action", "Action Taken"]
    row = ["A", "B", "9", "3", "4", "135", "无", ""]
    panel = observation(blank, [labels, row, ["C", "D", "2", "3", "4", "24", "", ""], *[blank] * 3])
    sample = {**panel, "tables": panel["tables"] * 2}
    closeups = iter(["135", "9", "3", "4"] * 2)

    def observe(*, images, response_schema, prompt):
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": next(closeups)}
        scope = current_scope()
        assert len(images) == 2 and "135" not in prompt
        assert set(scope["scan_cells"].split(",")) == {"3:3", "3:4", "3:5", "3:6"}
        value = top_read if scope["scan_table"] == "1" else "4"
        if value == "timeout":
            raise AIError("receipt_unknown")
        return printed_row(3, {3: "9", 4: "3", 5: value, 6: "135"})

    proof = check_scan(tmp_path, compare_row_values, sample, sample, stacked=True, detail=observe)
    issues = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    assert sum(issue.point_id.startswith("risk-action") for issue in issues) == 2
    (product,) = [issue for issue in issues if issue.point_id.startswith("risk-product")]
    assert all(src.locator.region[1] > 440 for src in product.sources)
    gap = "score-D" if top_read == "5" else "product"
    (missing,) = [out.gap for out in proof.outcomes if isinstance(out, Undetermined) and out.gap.point_id.endswith("/" + gap)]
    assert missing.failure is (ReadFailure.RECEIPT_UNKNOWN if top_read == "timeout" else None)
    if top_read != "5":
        return
    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    # Removing a contradicting receipt must not make it possible to assert both defects.
    baseline = proof.model_copy(update={"image_readings": proof.image_readings[:-2]})
    assert verify_plan(plan, doc, group, rule, baseline) is None

    def review(*, response_schema, **kw):
        assert response_schema["schema"]["title"] == "GridSurvey"
        return {"cells": [{"row": r, "column": c, "text": value} for r, values in enumerate([blank, *panel["tables"][0]["rows"]], 1) for c, value in enumerate(values, 1)]}

    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        deep = inspect_original(plan, doc, group, rule, proof)
    assert deep is not None
    assert inspect_original(plan, doc, group, rule, proof, survey_delta(proof, deep)) == verify_plan(plan, doc, group, rule, deep) == deep
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-D") for out in deep.outcomes)


def test_a_context_view_can_dispute_two_translations_of_no_action(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommended Action", "Action Taken"]

    def sample(action):
        a = observation(blank, [labels, ["A", "B", "9", "2", "5", "90", action, ""], *[blank] * 4])
        b = observation(blank, [labels, *[blank] * 5])
        return {**a, "tables": [*a["tables"], *b["tables"]]}

    proof = check_scan(tmp_path, compare_row_values, sample("なし"), sample("None"), stacked=True, detail=lambda **kw: {"cells": [{"row": 3, "column": 7, "text": "增加防错工装"}]})
    assert not any(isinstance(out, Violated) for out in proof.outcomes)
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/建议措施") for out in proof.outcomes)


@pytest.mark.parametrize(
    ("prior", "crop", "supplement", "known"),
    [
        (None, None, ["4", "4"], True),
        ("4", None, ["4"], True),
        ("7", None, ["4"], False),
        (None, None, ["4", None], False),
        ("4", None, [None, None], False),
        (None, "4", [None, "4"], False),
        (None, "4", ["4"], True),
    ],
)
def test_score_requires_two_unopposed_views_of_its_own_printed_cell(tmp_path, prior, crop, supplement, known):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]

    def sample(score):
        top = observation(blank, [labels, ["A", "B", "4", score, "3", "48", "", ""], *[blank] * 4])
        other = observation(blank, [labels, ["C", "D", "2", "4", "1", "8", "", ""], *[blank] * 4])
        return {**top, "tables": [*top["tables"], *other["tables"]]}

    replies = iter(supplement)

    def detail(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "GridContext":
            # Repeating the same number in another table view cannot
            # establish a printed digit if its local views remain illegible.
            return printed_row(3, {4: prior})
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": next(replies)}
        return {"cells": [{"index": 1, "text": next(replies)}]}

    proof = check_scan(tmp_path, compare_row_values, sample(prior), sample(crop), stacked=True, printed_score="4", detail=detail)
    pending = [out for out in proof.outcomes if isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-O")]
    assert len(pending) == (0 if known else 1)
    if known:
        (site,) = (check.locator for check in proof.target_checks if check.field == "初始O" and check.locator.region[1] < 440)
        assert site.region == pytest.approx((220, 90, 290, 160), abs=1.5)
        assert any(isinstance(out, Met) and any(src.locator == site and src.excerpt == "4" for src in out.witnesses) for out in proof.outcomes)
    assert not any(isinstance(out, Violated) for out in proof.outcomes)


def test_unconfirmed_action_priority_cannot_trigger_a_high_risk_defect(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "AP", "Recommendation", "Action Taken"]

    def reading(ap):
        first = observation(blank, [labels, ["A", "B", None, "2", "7", ap, "无", ""], *[blank] * 4])
        second = observation(blank, [labels, ["C", "D", None, "2", "7", "H", "无", ""], *[blank] * 4])
        return {**first, "tables": [*first["tables"], *second["tables"]]}

    def review(*, response_schema, **kwargs):
        return printed_row(3, {6: "H"}) if response_schema["schema"]["title"] == "GridContext" else {"text": "H"}

    proof = check_scan(tmp_path, compare_row_values, reading("H"), reading(None), stacked=True, detail=review)
    (defect,) = (point.defect for point in proof.outcomes if isinstance(point, Violated))
    assert defect.sources[0].excerpt == "H" and defect.sources[0].locator.region[1] > 440


def test_newly_confirmed_high_severity_activates_the_unresolved_action_in_the_same_pass(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Occ", "Sev", "Det", "RPN", "Recommendation", "Action Taken"]

    def reading(severity, action):
        first = observation(blank, [header, ["A", "B", "2", severity, "3", "54", action, ""], *[blank] * 4])
        second = observation(blank, [header, ["C", "D", "2", "4", "3", "24", "", ""], *[blank] * 4])
        return {**first, "tables": [*first["tables"], *second["tables"]]}

    def detail(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "GridContext":
            return printed_row(3, {4: "9", 7: None})
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": "9"}
        return {"cells": [{"index": 1, "text": "无"}]}

    proof = check_scan(tmp_path, compare_row_values, reading("9", "无"), reading(None, None), stacked=True, printed_score="9", detail=detail)
    (defect,) = (point.defect for point in proof.outcomes if isinstance(point, Violated))
    assert {source.excerpt for source in defect.sources} >= {"9", "无"}


def test_watermark_cannot_erase_a_conflicting_blank_reading(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]

    def sample(score):
        top = observation(blank, [labels, ["A", "B", "4", score, "3", "48", "", ""], *[blank] * 4])
        bottom = observation(blank, [labels, *[blank] * 5])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    def detail(**kwargs):
        return {"cells": [{"row": 3, "column": 4, "text": "4"}]}

    proof = check_scan(tmp_path, compare_row_values, sample(""), sample("4"), stacked=True, watermark=True, detail=detail)
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-O") for out in proof.outcomes)
    assert not any(isinstance(out, Violated) for out in proof.outcomes)


def test_obscured_score_is_not_blank_but_visible_operands_can_disprove_the_product(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
    top = observation(blank, [header, ["A", "B", "4", "", "3", "28", "", ""], *[blank] * 4])
    other = observation(blank, [header, *[blank] * 5])
    sample = {**top, "tables": [*top["tables"], *other["tables"]]}
    operands = iter(["28", "4", "3"])

    def observe(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": next(operands)}
        return printed_row(3, {3: "4", 4: "", 5: "3", 6: "28"})

    proof = check_scan(tmp_path, compare_row_values, sample, sample, stacked=True, detail=observe, watermark=True)
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-O") for out in proof.outcomes)
    (issue,) = (out.defect for out in proof.outcomes if isinstance(out, Violated))
    assert issue.point_id.startswith("risk-product") and {s.excerpt for s in issue.sources} == {"28", "4", "3"}


def test_shared_owner_and_date_need_independent_evidence_of_absence(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Responsibility and target date"]

    def sample(content):
        top = observation(blank, [header, ["A", "B", "9", "2", "3", "54", "加装工装", content], *[blank] * 4])
        bottom = observation(blank, [header, *[blank] * 5])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    # A second description of the same location must not retire the first problem in Deep.
    original = check_scan(tmp_path, compare_row_values, sample("无"), sample("无"), stacked=True)
    (missing,) = [out.defect for out in original.outcomes if isinstance(out, Violated)]
    for first, second in (("无", "None"), ("-", ".")):
        proof = check_scan(tmp_path, compare_row_values, sample(first), sample(second), stacked=True)
        (issue,) = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
        assert issue.point_id == missing.point_id
        assert "责任人和目标完成日期" in issue.observation and "看不清" not in issue.observation
        assert {s.excerpt for s in issue.sources} == {"9", first, second}
    for first, second in (("-", "…"), ("无", "张工 2027/05/01")):
        proof = check_scan(tmp_path, compare_row_values, sample(first), sample(second), stacked=True)
        assert not any(isinstance(out, Violated) for out in proof.outcomes)
        assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/责任人") for out in proof.outcomes)


def test_clipped_heading_cannot_supply_a_role_or_erase_two_compatible_views():
    from audit.tools.row_fields import agreed_header_roles

    labels = {
        (2, 2): ("Resp…y", "Responsibility", "Responsible"),
        (2, 3): ("Resp…y", "Responsibility"),
        (2, 4): ("Sta…", "Responsibility", "Responsible"),
        (2, 5): ("Responsibility", "Responsible", "Inspection…"),
    }
    aliases = {"责任": ("responsib",), "检验": ("inspection",)}
    assert list(agreed_header_roles(labels, aliases)) == [(2, 2, ("责任",))]
    readings = {(1, 1): ("Det", "Dete", "检测"), (2, 1): ("Det", "Dete"), (3, 1): ("Det", "Detail", "检测")}
    assert list(agreed_header_roles(readings, {"检测": ("det", "detection", "检测")}, exact=("检测",))) == [(1, 1, ("检测",))]


@pytest.mark.parametrize("other", ["Actual Completion Date", "Target Completion Date"])
def test_actual_date_and_recommender_cannot_close_a_scanned_planned_action(tmp_path, other):
    blank = [""] * 8

    def sample(qualifier):
        labels = ["Failure Mode", "Sev", "Occ", "Det", "RPN", "Recommended By", f"Responsibility / {qualifier}", "Action Taken"]
        top = observation(blank, [labels, ["A", "9", "2", "3", "54", "李工", "王工 2027/03/04", ""], *[blank] * 4])
        bottom = observation(blank, [labels, *[blank] * 5])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    proof = check_scan(tmp_path, compare_row_values, sample("Actual Completion Date"), sample(other), stacked=True)
    assert not any(isinstance(out, Met) and (out.point_id or "").endswith("/risk-action") for out in proof.outcomes)
    assert {out.gap.scope_label for out in proof.outcomes if isinstance(out, Undetermined)} & {"目标日期", "建议措施", "责任人"} == {"建议措施", "目标日期"}


@pytest.mark.parametrize("second_role", ["责任人及完成日期", "实际完成日期", None])
def test_two_local_views_can_resolve_a_clipped_role_but_cannot_supply_a_value(tmp_path, second_role):
    blank = [""] * 8
    header = ["Failure Mode", "Sev", "Occ", "Det", "RPN", "Recommendation", "Respo…y / Comp…on Date", "Action Taken"]
    top = observation(blank, [header, ["A", "9", "2", "3", "54", "加装工装", "-", ""], *[blank] * 4])
    other = observation(blank, [[*header[:6], "Approved By", "Action Taken"], *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *other["tables"]]}
    roles = iter(["责任人及完成日期", second_role])

    def detail(**kw):
        schema = kw["response_schema"]["schema"]["title"]
        if schema == "_Cells":
            return {"cells": [{"index": 1, "text": next(roles)}]}
        if schema == "_CellText":
            return {"text": "9"}
        return {"cells": []}

    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, detail=detail)
    findings = [out.defect for out in proof.outcomes if isinstance(out, Violated) and out.defect.point_id.startswith("risk-action")]
    if second_role == "责任人及完成日期":
        (finding,) = findings
        assert "责任人和目标完成日期" in finding.observation
        assert {s.excerpt for s in finding.sources} == {"9", "-"}
    else:
        assert not findings
        assert {"责任人", "目标日期"} <= {out.gap.scope_label for out in proof.outcomes if isinstance(out, Undetermined)}


@pytest.mark.parametrize("context_only", [True, False])
def test_a_repeated_date_does_not_finish_the_owner_search_in_a_shared_heading(tmp_path, context_only):
    blank = [""] * 8

    def sample(caption):
        labels = ["Failure Mode", "Sev", "Occ", "Det", "RPN", "Recommendation", caption, "Action Taken"]
        top = observation(blank, [labels, ["A", "9", "2", "3", "54", "加装工装", "-", ""], *[blank] * 4])
        other = observation(blank, [[*labels[:6], "责任人和完成日期", "Action Taken"], *[blank] * 5])
        return {**top, "tables": [*top["tables"], *other["tables"]]}

    def detail(**kw):
        schema = kw["response_schema"]["schema"]["title"]
        if schema == "_CellText":
            return {"text": "3"}
        if schema == "GridHeadings":
            return {"cells": [{"row": 2, "column": 7, "text": "责任人和完成日期" if context_only else "完成日期"}]}
        if schema == "_HeadingWords":
            return {"cells": [{"index": 1, "text": "责任人和完成日期"}]}
        return {"cells": []}

    proof = check_scan(tmp_path, compare_row_values, sample("Responsibility / Target Date"), sample("Target Date"), stacked=True, detail=detail)
    assert any(isinstance(out, Violated) and "责任人和目标完成日期" in out.defect.observation for out in proof.outcomes)


def test_numeric_neighbours_are_not_scores_even_when_their_names_start_with_rating_codes(tmp_path):
    blank = [""] * 8

    def panel(headers):
        return observation(blank, [["Failure Mode", "Potential Cause", *headers, "RPN", "Action Taken"], ["A", "B", "14", "20", "33", "4", "100", ""], *[blank] * 4])

    upper = panel(["Several tools", "Occupancy (%)", "Detail No.", "探测度 D"])
    lower = panel(["Sev", "Occurrence", "D…", "Notes"])
    reading = {**upper, "tables": [*upper["tables"], *lower["tables"]]}
    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True)
    assert {(c.locator.region[1] < 440, c.field) for c in proof.target_checks} == {(True, "初始D"), (False, "初始S"), (False, "初始O")}
    # The other three roles stay open on the examined page without claiming a score cell.
    unbound = [o.gap for o in proof.outcomes if isinstance(o, Undetermined) and "/score-" in o.gap.point_id and [s.locator for s in o.gap.sources] == [PdfPage(page=1)]]
    assert sorted(gap.scope_label for gap in unbound) == sorted(["严重度", "频度", "探测度"])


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
    proof = check_scan(tmp_path, compare_row_values, first, second, stacked=True)
    assert {c.field for c in proof.target_checks if c.locator.region[1] < 440} == {"初始S", "初始O", "初始D"}
    assert [c.field for c in proof.target_checks if c.locator.region[1] > 440] == ["初始S"]


@pytest.mark.parametrize("confirmation", ["探测度", "探测控制", "复评探测度", None])
def test_local_role_can_confirm_a_rating_only_with_a_full_printed_name_in_that_cell(tmp_path, confirmation):
    def reading(top, bottom):
        def panel(label):
            blank = [""] * 8
            labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", label, "RPN", "Action Taken", "Sev"]
            return observation(blank, [labels, ["A", "B", "5", "2", "5", "50", "", ""], *[blank] * 4])

        first = panel(top)
        return {**first, "tables": [*first["tables"], *panel(bottom)["tables"]]}

    responses = iter(("探测度", confirmation))

    def detail(**kw):
        if kw["response_schema"]["schema"]["title"] == "_Cells":
            return {"cells": [{"index": 1, "text": next(responses)}]}
        return {"cells": []}

    proof = check_scan(tmp_path, compare_row_values, reading("Detection", "D"), reading("Detec…", "D…"), stacked=True, detail=detail)
    initial = [c.locator.region[1] < 440 for c in proof.target_checks if c.field == "初始D"]
    assert initial == ([True] if confirmation == "探测度" else [])


def test_control_subheading_and_unsplit_rating_cells_cannot_become_score_targets(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Process Controls", None, "RPN", "Action Taken"]
    subheaders = ["", "", "", "", "Detection", None, "", ""]
    disputed = ["A", "B", None, "", "11", None, "240", ""]
    legible = ["C", "D", "11", "5", "12", None, "240", ""]
    panel = observation(blank, [header, subheaders, disputed, legible, blank, blank])
    reading = {**panel, "tables": [*panel["tables"], *panel["tables"]]}
    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, nested=True, detail=lambda **kwargs: {"text": "11"})
    assert {check.field for check in proof.target_checks} == {"初始S", "初始O"}
    assert len(proof.target_checks) == 4
    defects = [point.defect for point in proof.outcomes if isinstance(point, Violated)]
    assert [defect.actual for defect in defects] == ["11", "11"]
    assert any(isinstance(point, Undetermined) and "严重度" in point.gap.reason for point in proof.outcomes)


@pytest.mark.parametrize("cells", [("81", "4", "4", "5"), (None, "4", "4", "5"), ("81", "9", "4", "5")], ids=["confirmed", "obscured-product", "disputed-factor"])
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
    closeups = iter(cells)

    def detail(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": next(closeups)}
        return {"cells": [{"row": 6, "column": col, "text": value} for col, value in enumerate(top["tables"][0]["rows"][4][2:6], 3)]}

    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, broken=True, detail=detail)
    defects = [point.defect for point in proof.outcomes if isinstance(point, Violated)]
    if cells[0] == "81":
        # Even with a disputed S, no integral rating can make S × 4 × 5 equal 81.
        assert [defect.sources[0].excerpt for defect in defects] == ["81"]
        if cells[1] == "9":
            assert len(defects[0].sources) == 3
            assert any(isinstance(p, Undetermined) and p.gap.point_id.endswith("第6行/score-S") for p in proof.outcomes)
    else:
        assert not defects
        assert any(isinstance(point, Undetermined) and "第6行" in point.gap.reason and "RPN" in point.gap.reason for point in proof.outcomes)
    assert {check.field for check in proof.target_checks if 89 <= check.locator.region[1] < 159} == {"初始O", "初始D"}
    assert any(isinstance(point, Undetermined) and "RPN" in point.gap.reason for point in proof.outcomes)


@pytest.mark.parametrize("partial", [True, False])
def test_unconfirmed_plan_columns_cannot_prove_the_plan_is_absent(tmp_path, partial):
    index = observation(["序号"], [["1"], ["2"]])
    plan = observation(["序号", "量具名称", "特性名称"], [["1", "卡尺", "孔深"], ["2", "量规", "内径"]])
    proof = check_scan(tmp_path, clause_1, plan if partial else index, index)
    assert proof.status == ("UNABLE" if partial else "NA")
    if partial:
        assert "第1页" in proof.derive_reason()


def test_partial_headers_do_not_prove_required_characteristic_columns_missing(tmp_path):
    index = observation(["序号"], [["1"], ["2"]])
    features = observation(["序号", "产品特性", "特性值", "特性类别"], [["1", "长度", "10", "SC"], ["2", "高度", "20", "SC"]])
    proof = check_scan(tmp_path, required_record_fields, index, features)
    assert proof.status == "UNABLE" and "第1页" in proof.derive_reason()


def test_unconfirmed_second_row_keeps_the_first_rows_proven_missing_gauge_id(tmp_path):
    columns = ["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"]
    rows = [["1", "AB-4", "卡尺", "", "长度", "GR&R"], ["2", "AB-4", "量规", "G2", "孔径", "GR&R"]]
    proof = check_scan(tmp_path, clause_1, observation(columns, rows), observation(columns, rows[:1]))
    assert proof.status == "NG"
    (defect,) = (point.defect for point in proof.outcomes if isinstance(point, Violated))
    assert "量具编号" in defect.observation and "第1页" in defect.observation
    assert any(isinstance(point, Undetermined) for point in proof.outcomes)


def test_an_unread_score_does_not_hide_an_impossible_product_or_fill_the_operand(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
    panel = observation(blank, [labels, ["A", "B", "3", None, "4", "47", "", ""], ["C", "D", "3", None, "4", "48", "", ""], *[blank] * 3])
    other = observation(blank, [labels, *[blank] * 5])
    reading = {**panel, "tables": [*panel["tables"], *other["tables"]]}
    operands = iter(["47", "3", "4"])
    proof = check_scan(
        tmp_path,
        compare_row_values,
        reading,
        reading,
        stacked=True,
        detail=lambda **kw: {"text": next(operands)} if "text" in kw["response_schema"]["schema"]["properties"] else printed_row(3, {3: "3", 5: "4", 6: "47"}),
    )
    (problem,) = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    assert {src.excerpt for src in problem.sources} == {"47", "3", "4"}
    assert len([out for out in proof.outcomes if isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-O")]) == 2


def test_partial_product_can_rule_out_joint_compliance_without_proving_a_high_score(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommended Action", "Action Taken"]
    rows = [["A", "B", None, "3", "2", product, "无", ""] for product in ("60", "48")]
    top = observation(blank, [labels, *rows, *[blank] * 3])
    other = observation(blank, [labels, *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *other["tables"]]}
    operands = iter(["60", "3", "2"])
    proof = check_scan(
        tmp_path,
        compare_row_values,
        reading,
        reading,
        stacked=True,
        detail=lambda **kw: {"text": next(operands)} if "text" in kw["response_schema"]["schema"]["properties"] else printed_row(3, {4: "3", 5: "2", 6: "60"}),
    )
    (conflict,) = [o.defect for o in proof.outcomes if isinstance(o, Violated)]
    assert {s.excerpt for s in conflict.sources} == {"60", "3", "2", "无"}
    assert "若属高风险" in conflict.requirement and "RPN" in conflict.requirement and labels[6] in conflict.requirement
    assert "S=10" not in conflict.observation
    assert sum(isinstance(o, Undetermined) and o.gap.point_id.endswith("/score-S") for o in proof.outcomes) == 2


@pytest.mark.parametrize("disputed_reply", ["5", None, "omitted", "duplicate"])
def test_a_context_read_must_corroborate_the_same_cell_and_never_resolve_a_conflict_by_vote(tmp_path, disputed_reply):
    blank = [""] * 8

    def panel(first, disputed):
        labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommended Action", "Action Taken"]
        rows = [labels, ["Q", "B", first, "2", "7", "70", "", ""], ["C", "D", disputed, "2", "7", "70", "", ""], *[blank] * 3]
        return observation(blank, rows)

    def reading(a, b):
        top = panel(a, b)
        return {**top, "tables": [*top["tables"], *panel("5", "5")["tables"]]}

    def detail(**kw):
        # A surplus address cannot change the agreed O or erase the separately addressed S.
        cells = [{"row": 3, "column": 4, "text": "9"}, {"row": 3, "column": 3, "text": "5"}]
        if disputed_reply == "duplicate":
            cells.extend({"row": 4, "column": 3, "text": text} for text in ("5", "6"))
        elif disputed_reply != "omitted":
            cells.append({"row": 4, "column": 3, "text": disputed_reply})
        return {"cells": cells}

    proof = check_scan(tmp_path, compare_row_values, reading(None, "6"), reading("5", "5"), stacked=True, detail=detail)
    unread = [out.gap.point_id for out in proof.outcomes if isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-S")]
    assert len(unread) == 1 and "第4行" in unread[0]
    assert proof.execution_gap == (ReadFailure.INVALID_OUTPUT.reason if disputed_reply in ("omitted", "duplicate") else None)


def test_deep_recovers_a_reading_only_at_its_original_address_and_the_host_recomputes_it(tmp_path):
    blank = [""] * 8

    def reading(value):
        headings = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
        top = observation(blank, [headings, ["A", "B", value, "2", "3", "54", "", ""], *[blank] * 4])
        bottom = observation(blank, [headings, *[blank] * 5])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    base = check_scan(tmp_path, compare_row_values, reading(None), reading("9"), stacked=True)
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-S") for out in base.outcomes)
    plan, doc, group, rule = pfmea_review_inputs(tmp_path)

    def supplement(**kw):
        assert len(kw["images"]) == 2  # full original and its labelled table
        top = current_scope()["scan_table"] == "1"
        if kw["response_schema"]["schema"]["title"] == "GridRemainder":
            # A correction cannot vote again on the first observation.
            return printed_row(3, {4: "2" if top else "", 3: "1"})
        return printed_row(3, {3: "9" if top else ""})

    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=supplement, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        revised = inspect_original(plan, doc, group, rule, base)
    assert revised is not None
    assert not any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-S") for out in revised.outcomes)
    delta = survey_delta(base, revised)
    top_survey, bottom_survey = (r for r in delta if r.operation == "GridSurvey")
    assert top_survey.frames != bottom_survey.frames
    assert [p.checked for p in scan_survey_scope(base, delta)] == [2, 2]
    assert inspect_original(plan, doc, group, rule, base, delta) == revised
    assert verify_plan(plan, doc, group, rule, revised) == revised
    unrelated = top_survey.model_copy(update={"facts": printed_row(3, {4: "2"})})
    partial = inspect_original(plan, doc, group, rule, base, (unrelated,))
    assert partial is not None and partial.outcomes == base.outcomes
    assert survey_delta(base, partial) == (unrelated,)
    top, bottom = scan_survey_scope(base, (unrelated,))
    assert top.checked == 1 and (3, 3) in top.missing and (3, 4) not in top.missing
    assert bottom.checked == 0 and not bottom.complete


@pytest.mark.parametrize("failed_crop", [False, True])
def test_survey_opens_the_original_when_the_initial_inventory_omits_both_panels(tmp_path, monkeypatch, failed_crop):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
    panels = [observation(blank, [header, [name, "B", score, "5", "4", "100", "", ""], *[blank] * 4]) for name, score in (("A", "5"), ("B", "11"))]
    reading = {**panels[0], "tables": [item["tables"][0] for item in panels]}
    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, detail=lambda **kwargs: {"text": "11"})
    # Only a confirmed first-panel check reached the initial inventory.
    initial = ClauseProof(outcomes=(next(out for out in proof.outcomes if isinstance(out, Met)),))
    assert initial.status == "PASS"
    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    (missing,) = scan_survey_scope(initial, (), original=doc)
    assert missing.page == 1 and not missing.complete
    pair = scan.ScanPair.model_validate(proof.image_readings[0].facts)
    with fitz.open(doc.path) as pdf:
        manifest = scan._draw_scans(pdf, tmp_path / "review.pdf", {1: pair}, {}, {})
    grants = iter(pair.grids)

    def review(*, response_schema, **kw):
        if response_schema["schema"]["title"] == "_CellText":
            assert not failed_crop and len(kw["images"]) == 2
            return {"text": "11"}
        return {"cells": [{"row": r + 1, "column": c + 1, "text": None} for r, c, *_ in next(grants).spans]}

    def unavailable(*args):
        raise OSError("close-up unavailable")

    if failed_crop:
        monkeypatch.setattr(scan, "focused_cell", unavailable)

    with bind_runtime(SimpleNamespace(readable_pdf=lambda path: (str(path), manifest), read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        revised = inspect_original(plan, doc, group, rule, initial)
    assert revised is not None
    delta = survey_delta(initial, revised)
    assert inspect_original(plan, doc, group, rule, initial, delta) == verify_plan(plan, doc, group, rule, revised) == revised
    coverage = scan_survey_scope(initial, delta, original=doc)
    assert len(coverage) == 2 and all(p.complete for p in coverage)
    if failed_crop:
        assert delta[-1].operation == "_CellText" and delta[-1].failure is ReadFailure.FAILED
        assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-S") and out.gap.failure is ReadFailure.FAILED for out in revised.outcomes)
        assert not any(isinstance(out, Violated) and out.defect.actual == "11" for out in revised.outcomes)
    else:
        assert revised.status == "NG" and any(isinstance(out, Violated) and out.defect.actual == "11" for out in revised.outcomes)


def test_review_excerpt_is_neither_a_contradiction_nor_a_second_complete_reading():
    from audit.checker_lib.uaes.tables import ScanSheet
    from openpyxl import Workbook

    sheet = Workbook().active
    bilingual = "機能喪失\nLoss of function"
    sheet.append([bilingual, scan.UNREADABLE, bilingual, bilingual, "工序\nStep 10", "不合格品NG"])
    reads = {(1, col): (c.value, c.value) for col, c in enumerate(sheet[1], 1)}
    reads[1, 2] = (bilingual,)
    panel = ScanSheet(None, sheet, 1, {}, reads)
    panel.corroborate({(1, i): value for i, value in enumerate(["Loss of function", "Loss of function", "function", "Normal function", "Step 10", "NG"], 1)}, view="survey")
    assert [cell.value for cell in sheet[1]] == [bilingual, *[scan.UNREADABLE] * 5]


@pytest.mark.parametrize("first_read_missing", [True, False])
def test_survey_can_complete_a_null_closeup_only_with_unopposed_same_cell_support(tmp_path, first_read_missing):
    blank = [""] * 8
    labels = ["Failure Mode", "Sev", "Occ", "Det", "Current Process Controls Detection", "RPN", "Recommendation", "Action Taken"]
    rows = [[f"A{d}", "3", "2", str(d), "None", str(6 * d), "", ""] for d in range(2, 7)]
    panel = observation(blank, [labels, *rows[:4], blank])
    other = observation(blank, [labels, rows[4], *[blank] * 4])
    reading = {**panel, "tables": [*panel["tables"], *other["tables"]]}
    closeups = iter([None, None, None, "8", "failed"])

    def observe(*, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "GridContext":
            return printed_row(3, {4: None})
        value = next(closeups)
        if value == "failed":
            raise AIError("receipt_unknown")
        return {"text": value}

    if first_read_missing:
        # The isolated crop is legible. D becomes usable only when the survey
        # supplies the first matching table reading, after the null close-up.
        first_row = [*rows[0]]
        first_row[3] = None
        initial = observation(blank, [labels, first_row, *rows[1:4], blank])
        first = {**initial, "tables": [*initial["tables"], *other["tables"]]}
    else:
        first = reading
    base = check_scan(tmp_path, compare_row_values, first, reading, stacked=True, detail=observe, printed_score="2")
    assert not any(isinstance(o, Violated) for o in base.outcomes)
    panels = iter(scan.ScanPair.model_validate(base.image_readings[0].facts).grids)
    answers = iter([{3: "2", 4: None, 5: "9", 6: "5"}, {3: "6"}])

    def review(*, response_schema, **kwargs):
        assert response_schema["schema"]["title"] == "GridSurvey"
        # Confirmed, no new reading, conflicting survey, conflicting close-up, failed close-up.
        values = next(answers)
        return {"cells": [{"row": r + 1, "column": c + 1, "text": values.get(r + 1) if c == 3 else None} for r, c, *_ in next(panels).spans]}

    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        deep = inspect_original(plan, doc, group, rule, base)
    assert deep is not None
    assert inspect_original(plan, doc, group, rule, base, survey_delta(base, deep)) == verify_plan(plan, doc, group, rule, deep) == deep
    (issue,) = [out.defect for out in deep.outcomes if isinstance(out, Violated)]
    assert {s.excerpt for s in issue.sources} == {"2", "None"}
    unresolved = [out.gap for out in deep.outcomes if isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-D")]
    assert len(unresolved) == 4 and [gap.failure for gap in unresolved if gap.failure] == [ReadFailure.RECEIPT_UNKNOWN]


def test_review_of_another_operand_cannot_clear_conflicting_closeup(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommended Action", "Action Taken"]
    top = observation(blank, [labels, ["A", "B", "5", "3", "4", "40", "", ""], *[blank] * 4])
    other = observation(blank, [labels, *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *other["tables"]]}
    closeups = iter(["40", "1", "3", "4"])

    def observe(*, response_schema, **kwargs):
        return {"text": next(closeups)} if response_schema["schema"]["title"] == "_CellText" else printed_row(3, {4: "3", 5: "4", 6: "40"})

    base = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, detail=observe)

    def disputes(proof):
        return {out.gap.point_id.rsplit("/", 1)[-1] for out in proof.outcomes if isinstance(out, Undetermined)}

    assert "score-S" in disputes(base)
    panels = iter(scan.ScanPair.model_validate(base.image_readings[0].facts).grids)

    def review(**kwargs):
        # The product is now possible with O=2. There is still a 5 vs 1 dispute on S.
        fresh = {(2, 2): " ５ ", (2, 3): "2"}
        return {"cells": [{"row": r + 1, "column": c + 1, "text": fresh.get((r, c))} for r, c, *_ in next(panels).spans]}

    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        revised = inspect_original(plan, doc, group, rule, base)
    assert revised is not None and {"score-S", "score-O"} <= disputes(revised)
    assert verify_plan(plan, doc, group, rule, revised) == revised


@pytest.mark.parametrize("response", ["failed_remainder", "token_limit", "partial_split", "receipt_unknown"])
def test_panel_recovery_preserves_verified_addresses_and_does_not_repeat_uncertain_requests(tmp_path, response):
    labels = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
    blank = [""] * 8
    panel = observation(blank, [labels, ["A", "B", "4", "4", "4", "64", "", ""], *[blank] * 4])
    sample = {**panel, "tables": panel["tables"] * 2}
    base = check_scan(tmp_path, compare_row_values, sample, sample, stacked=True)
    plan, doc, group, rule = pfmea_review_inputs(tmp_path)

    def partial(*, response_schema, **kwargs):
        if response == "failed_remainder":
            if response_schema["schema"]["title"] == "GridRemainder":
                raise AIError("queue_timeout")
            return {"cells": [{"row": 3, "column": 4, "text": "4"}]}
        if response_schema["schema"]["title"] == "GridSurvey":
            raise AIError("receipt_unknown" if response == "receipt_unknown" else "token_limit")
        assert response != "receipt_unknown"
        if response == "partial_split" and "7:1" in current_scope()["scan_cells"].split(","):
            # A value outside this part cannot complete the remaining addresses.
            return {"cells": [{"row": 3, "column": 4, "text": "4"}]}
        return {"cells": [{"row": r, "column": c, "text": value} for r, row in enumerate([blank, *panel["tables"][0]["rows"]], 1) for c, value in enumerate(row, 1)]}

    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=partial, allow_model_tools=True, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        checked = inspect_original(plan, doc, group, rule, base)
    assert checked is not None
    delta = survey_delta(base, checked)
    panels = scan_survey_scope(base, delta)
    if response == "failed_remainder":
        assert [(p.checked, p.failure) for p in panels] == [(1, ReadFailure.QUEUE_TIMEOUT)] * 2
        assert all((3, 4) not in p.missing for p in panels)
    elif response == "receipt_unknown":
        assert [(p.checked, p.failure) for p in panels] == [(0, ReadFailure.RECEIPT_UNKNOWN)] * 2
    elif response == "partial_split":
        assert all(0 < p.checked < p.total and (7, 1) in p.missing and not p.complete for p in panels)
        assert checked.execution_gap
        forged = tuple(r.model_copy(update={"recovered_by_split": True}) if r.operation == "GridSurvey" else r for r in delta)
        assert inspect_original(plan, doc, group, rule, base, forged) is None
    else:
        assert len(panels) == 2 and all(p.complete for p in panels)
        assert not checked.execution_gap
    assert inspect_original(plan, doc, group, rule, base, delta) == verify_plan(plan, doc, group, rule, checked) == checked


@pytest.mark.parametrize("first_survey", ["11", "9", None])
def test_deep_must_check_a_new_outlier_in_its_own_cell_after_reviewing_both_tables(tmp_path, first_survey):
    def reading(bottom):
        blank = [""] * 8
        headings = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
        rows = [observation(blank, [headings, [name, "B", score, "5", "4", "100", "", ""], *[blank] * 4]) for name, score in (("A", "11"), ("C", bottom))]
        return {**rows[0], "tables": [row["tables"][0] for row in rows]}

    readings = iter([first_survey, "11"])

    def observe(*, images, response_schema, **kwargs):
        if response_schema["schema"]["title"] == "_CellText":
            return {"text": "11"}
        value = next(readings) if response_schema["schema"]["title"] == "GridSurvey" else None
        return {"cells": [{"row": 3, "column": 3, "text": value}]}

    def outliers(proof):
        return {out.defect.source.locator.region for out in proof.outcomes if isinstance(out, Violated) and out.defect.field == "初始S"}

    base = check_scan(tmp_path, compare_row_values, reading(None), reading("11"), stacked=True, detail=observe)
    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=observe, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        revised = inspect_original(plan, doc, group, rule, base)
    assert len(outliers(base)) == 1 and revised is not None
    assert len(outliers(revised) - outliers(base)) == 1
    if first_survey == "9":
        assert not outliers(base) & outliers(revised)
        assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-S") for out in revised.outcomes)
    else:
        assert outliers(base) <= outliers(revised)
    extra = survey_delta(base, revised)
    assert inspect_original(plan, doc, group, rule, base, extra) == verify_plan(plan, doc, group, rule, revised) == revised
    # Removing the second cell's close-up must not transfer the top table's outlier to the lower one.
    incomplete = inspect_original(plan, doc, group, rule, base, tuple(r for r in extra if r.operation != "_CellText"))
    assert incomplete is None or outliers(incomplete) == outliers(base) & outliers(revised)


@pytest.mark.parametrize(("scores", "written", "high"), [(("4", "4", "4"), "160", True), (("5", "6", "5"), "60", False)])
def test_disputed_severity_does_not_cancel_or_create_a_printed_high_risk(tmp_path, scores, written, high):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommended Action", "Action Taken"]
    top = observation(blank, [header, ["A", "B", *scores, written, "无", ""], *[blank] * 4])
    other = observation(blank, [header, *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *other["tables"]]}
    operands = iter([written, "2", *scores[1:]])
    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True, detail=lambda **kw: {"text": next(operands)})
    points = [p.defect for p in proof.outcomes if isinstance(p, Violated)]
    assert any(isinstance(p, Undetermined) and p.gap.point_id.endswith("/score-S") for p in proof.outcomes)
    if high:
        (action,) = points
        assert action.point_id.startswith("risk-action") and action.sources[0].excerpt == written
    else:
        assert not points


def test_printed_product_does_not_displace_the_action_priority_column(tmp_path):
    blank = [""] * 8
    header = ["Failure Mode", "Sev", "Occ", "Det", "RPN", "AP", "Recommended Action", "Action Taken"]
    rows = [["A", "7", "9", "1", "63", "H", "无", "无"], ["B", "4", "6", "6", "144", "M", "无", "无"]]
    top = observation(blank, [header, *rows, *[blank] * 3])
    other = observation(blank, [header, *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *other["tables"]]}
    proof = check_scan(tmp_path, compare_row_values, reading, reading, stacked=True)
    (action,) = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    assert action.point_id.startswith("risk-action") and any(s.excerpt == "H" for s in action.sources)
    products = [out for out in proof.outcomes if isinstance(out, Met) and (out.point_id or "").endswith("/initial-risk-value")]
    for product, row in zip(sorted(products, key=lambda p: p.witnesses[0].locator.region[1]), rows, strict=True):
        cells = sorted(product.witnesses, key=lambda s: s.locator.region[0])
        assert len({s.locator.region[1] for s in cells}) == 1
        assert [s.excerpt for s in cells] == row[1:5]


@pytest.mark.parametrize(
    ("second_owner", "second_control", "entry"),
    [("責任者 完了目標日", "None", "-"), ("Action Taken", "自动防错", "-"), ("Completion Date", "自动防错", "-"), ("Completion Date", "自动防错", "Ann"), ("Date", "自动防错", "-")],
)
def test_missing_heading_and_control_are_recovered_only_at_their_address(tmp_path, second_owner, second_control, entry):
    from copy import deepcopy

    blank = [""] * 8
    header = ["Failure Mode", "Sev", "Occ", None, "Current Process Controls Detection", "RPN", "Recommendation", None]
    top = observation(blank, [header, ["A", "9", "2", "3", None, "54", "加装工装", entry], *[blank] * 4])
    other = observation(blank, [[*header[:3], "Det", *header[4:7], "Responsibility and target date"], *[blank] * 5])
    reading = {**top, "tables": [*top["tables"], *other["tables"]]}
    first = deepcopy(reading)
    first["tables"][0]["rows"][0][3] = "Detection"
    controls = iter(["なし None", second_control])

    def detail(**kw):
        schema = kw["response_schema"]["schema"]["title"]
        if schema == "_CellText":
            return {"text": "3"}
        if schema == "GridContext":
            return {"cells": [{"row": r, "column": c, "text": None} for r, c in ((2, 4), (2, 8), (3, 5))]}
        if schema == "GridHeadings":
            return {"cells": [{"row": 2, "column": 8, "text": "Responsibility and target date"}, {"row": 2, "column": 4, "text": "De…"}]}
        if schema == "_HeadingWords":
            return {"cells": [{"index": 2, "text": second_owner}, {"index": 1, "text": "検出度"}]}
        return {"cells": [{"index": 1, "text": next(controls)}]}

    proof = check_scan(tmp_path, compare_row_values, first, reading, stacked=True, detail=detail)
    defects = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    if second_control == "None":
        assert any("责任人和目标完成日期" in d.observation and {s.excerpt for s in d.sources} == {"9", "-"} for d in defects)
        assert any("无探测措施" in d.observation and {s.excerpt for s in d.sources} == {"3", "なし None"} for d in defects)
    else:
        pending = {out.gap.point_id.rsplit("/", 1)[-1] for out in proof.outcomes if isinstance(out, Undetermined)}
        assert {"责任人", "探测控制"} <= pending
        if second_owner == "Completion Date" and entry == "-":
            assert "目标日期" not in pending
            assert len(defects) == 1 and "目标完成日期" in defects[0].requirement and "责任人" not in defects[0].requirement
        else:
            assert not defects and "目标日期" in pending
        return

    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    panels = iter(scan.ScanPair.model_validate(proof.image_readings[0].facts).grids)

    def review(*, images, **kwargs):
        assert len(images) == 2  # Recompute the initial close-ups exclusively from their receipts.
        return {"cells": [{"row": r + 1, "column": c + 1, "text": "Sev" if (r, c) == (1, 1) else None} for r, c, *_ in next(panels).spans]}

    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        deep = inspect_original(plan, doc, group, rule, proof)
    assert deep is not None
    delta = survey_delta(proof, deep)
    assert inspect_original(plan, doc, group, rule, proof, delta) == verify_plan(plan, doc, group, rule, deep) == deep
    # Even genuine standard crops cannot substitute for an independent review.
    initial = proof.model_copy(update={"image_readings": proof.image_readings[:1]})
    assert inspect_original(plan, doc, group, rule, initial, proof.image_readings[1:]) is None


def test_a_bilingual_work_instruction_cannot_hide_a_second_control(tmp_path):
    blank = [""] * 8
    labels = ["Failure Mode", "Prevention", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
    manual = "Preparation of operation manual"

    def sample(prefix, suffix):
        first = ["A", prefix + manual, "4", "3", "5", "60", "", ""]
        second = ["B", prefix + manual + suffix, "4", "3", "5", "60", "", ""]
        top = observation(blank, [labels, first, second, *[blank] * 3])
        other = observation(blank, [labels, *[blank] * 5])
        return {**top, "tables": [*top["tables"], *other["tables"]]}

    def observe(*, response_schema, **kwargs):
        return {"text": "3"} if response_schema["schema"]["title"] == "_CellText" else {"cells": []}

    proof = check_scan(tmp_path, compare_row_values, sample("作業手順書の作成\n", "\n联锁防错"), sample("", ""), stacked=True, detail=observe)
    (issue,) = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
    assert "仅人工指导书" in issue.observation and {s.excerpt for s in issue.sources} == {"3", "作業手順書の作成\n" + manual}
    assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("第4行/预防控制") for out in proof.outcomes)


def test_a_missing_peer_needs_the_submission_inventory_not_an_ocr_of_the_risk_table(tmp_path):
    from audit.checkers.uaes.U07.checker import cover_by_keys
    from audit.contracts import AuditInput
    from audit.proofs import SupplyDefect

    path = tmp_path / "part.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_image(page.rect, stream=page.get_pixmap().tobytes("png"))
        pdf.save(path)

    peer = AuditInput(audit_id="peer", file_url=str(path), file_metadata={"role": "reference"})
    with bind_runtime(SimpleNamespace(readable_pdf=lambda _: pytest.fail("Inventory check requested unrelated OCR"))):
        absent = cover_by_keys(path)
        unknown = cover_by_keys(path, GroupContextInput(by_audit_id={"peer": peer}))
        unavailable = cover_by_keys(path, GroupContextInput(unavailable_files={"peer": "E12"}))
    assert absent.status == "NG" and not absent.proof.execution_gap
    assert any(isinstance(out, Violated) and isinstance(out.defect, SupplyDefect) and out.defect.mode == "missing" for out in absent.proof.outcomes)
    assert unknown.status == "UNABLE"
    assert unavailable.status in {"UNABLE", "ERR"}


@pytest.mark.parametrize(("dpi", "second_value"), [(150, "2"), (150, "3"), (150, None), (200, "2")], ids=["corroborated", "conflict", "unread", "only-whole-table"])
def test_a_missing_tile_needs_every_affected_cell_in_the_right_table(tmp_path, dpi, second_value):
    blank = [""] * 8
    header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]

    def reading(s, o):
        top = observation(blank, [header, ["A", "B", "5", "2", "7", "70", "", ""], *[blank] * 4])
        bottom = observation(blank, [header, ["C", "D", s, o, "7", "70", "", ""], *[blank] * 4])
        return {**top, "tables": [*top["tables"], *bottom["tables"]]}

    # Each table has 42 physical anchors including its merged margins. Only the lower one lost R3C3–4.
    gap = scan.GridMiss(dpi=dpi, cells=(53, 54), failure=ReadFailure.RECEIPT_UNKNOWN)

    def reread(**kwargs):
        return {"cells": [{"row": 3, "column": 3, "text": "5"}, {"row": 3, "column": 4, "text": second_value}]}

    views = (reading(None, None), reading("5", "2"))
    proof = check_scan(tmp_path, compare_row_values, *(views if dpi == 150 else reversed(views)), stacked=True, detail=reread, missed=(gap,))
    receipt = proof.image_readings[0]
    assert receipt.failure == gap.failure and scan.ScanPair.model_validate(receipt.facts).missed == (gap,)
    if second_value == "2" and dpi == 150:
        assert proof.execution_gap is None
        return

    assert proof.execution_gap == gap.failure.reason
    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    forged = proof.model_copy(update={"reconciled_scans": receipt.frames})
    assert verify_plan(plan, doc, group, rule, forged) is None
    panels = iter(scan.ScanPair.model_validate(receipt.facts).grids)

    def review(**kwargs):
        return {"cells": [{"row": r + 1, "column": c + 1, "text": "2" if (r, c) == (2, 3) else None} for r, c, *_ in next(panels).spans]}

    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        deep = inspect_original(plan, doc, group, rule, proof)
    assert deep is not None and deep.image_readings[0] == receipt
    assert deep.execution_gap == (gap.failure.reason if second_value == "3" or dpi == 200 else None)
    assert inspect_original(plan, doc, group, rule, proof, survey_delta(proof, deep)) == deep


def test_independent_failures_on_one_page_only_clear_at_their_verified_addresses(tmp_path):
    def panel(s, o):
        blank = [""] * 8
        header = ["Failure Mode", "Potential Cause", "Sev", "Occ", "Det", "RPN", "Recommendation", "Action Taken"]
        return observation(blank, [header, ["A", "B", s, o, "7", "70", "", ""], *[blank] * 4])["tables"][0]

    first = {"title": None, "header": [], "tables": [panel("5", "2"), panel(None, None)]}
    second = {**first, "tables": [panel("5", "2"), panel("5", "2")]}
    missing = (scan.GridMiss(dpi=150, cells=(53,), failure=ReadFailure.NOT_SENT), scan.GridMiss(dpi=150, cells=(54,), failure=ReadFailure.RECEIPT_UNKNOWN))
    proof = check_scan(tmp_path, compare_row_values, first, second, stacked=True, detail=lambda **_: printed_row(3, {3: None, 4: None}), missed=missing)
    assert set(proof.execution_gap.split("；")) == {gap.failure.reason for gap in missing}

    # The survey recovers only the first failed cell. The other request is still unaccounted for.
    panels = iter(scan.ScanPair.model_validate(proof.image_readings[0].facts).grids)

    def review(**kwargs):
        return {"cells": [{"row": r + 1, "column": c + 1, "text": "5" if (r, c) == (2, 2) else None} for r, c, *_ in next(panels).spans]}

    plan, doc, group, rule = pfmea_review_inputs(tmp_path)
    with bind_runtime(SimpleNamespace(read_ocr_visual_facts=review, convert_pdf_to_excel=convert_pdf_to_excel_auto)):
        deep = inspect_original(plan, doc, group, rule, proof)
    assert deep is not None and deep.execution_gap == ReadFailure.RECEIPT_UNKNOWN.reason
    assert deep.image_readings[0] == proof.image_readings[0]
    assert inspect_original(plan, doc, group, rule, proof, survey_delta(proof, deep)) == deep

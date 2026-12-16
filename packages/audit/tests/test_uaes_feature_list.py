"""A new part and layout, not a sample-specific verdict. Exercise the production clause entry."""

from operator import itemgetter

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U12.checker import reciprocal_coverage, required_fields_and_marks, required_record_fields
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap
from audit.tools.records import matching_indices
from openpyxl import Workbook


def checked_proof(result, target_version, *peer_versions):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", "U12")["rules"] if rule["id"] == result.clause_id)
    checked = ProofChecker.check_evidence(proof, target_version=target_version, allowed_versions=(target_version, *peer_versions), rule_text=text)
    assert checked.ok, checked.errors
    assert proof.status == result.status
    return proof


def submitted(tmp_path, records, labels=("零件号", "编号", "特性名称", "规格/公差", "分类")):
    path = tmp_path / "attachment.xlsx"
    book = Workbook()
    tab = book.active
    tab.title = "Ax-特殊特性清单"
    tab.append(["作业版本 R2"])
    tab.append(labels)
    for values in records:
        tab.append(values)
    book.save(path)
    book.close()
    return path


def test_unique_key_and_complete_secondary_observations_are_independent_of_the_domain():
    data = [("ABC", "same", "L"), ("ABC", "same", "R")]
    key = itemgetter(0, 1)
    tie = itemgetter(2)
    assert matching_indices(data[1], data, key=key, tie_break=tie) == [1]
    assert matching_indices(data[1], [(*data[0][:2], ""), data[1]], key=key, tie_break=tie) == [0, 1]
    assert matching_indices(("ABC", "", "R"), data, key=key, tie_break=tie) == []


@pytest.mark.parametrize(("spec", "status"), [("25±0.3", "PASS"), (None, "NG")])
def test_required_cells_cite_the_written_row(tmp_path, spec, status):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", spec, "CC"]])
    item = required_record_fields(source)
    assert (item.status, item.clause_id, item.priority) == (status, "SCL:2", "P1")
    proof = checked_proof(item, source.name)
    assert "按本件号Valve-81过滤" in item.suggestions and "参与判定1行" in item.suggestions
    assert any(getattr(loc.locator, "sheet", None) == "Ax-特殊特性清单" for loc in item.evidence.sources)
    if status == "NG":
        assert "特性及公差" in item.suggestions
        (defect,) = proof.proof_points()
        assert isinstance(defect, TargetDefect) and defect.source.locator.cell == "D3"


def test_unsubmitted_and_unread_sources_are_not_equivalent(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"]])
    materials = required_fields_and_marks(source)
    assert materials.status == "NG"
    proof = checked_proof(materials, source.name)
    point = next(p for p in proof.proof_points() if p.point_id == "material:Ax-特殊特性清单:3")
    assert isinstance(point, ScopeDefect) and point.sources and point.scope.is_complete
    assert "表头未见物料名称" in materials.suggestions
    no_peer = reciprocal_coverage(source)
    assert no_peer.status == "NA" and checked_proof(no_peer, source.name).status == "NA"
    unresolved = AuditInput(audit_id="unclassified", file_url=str(source))
    assert reciprocal_coverage(source, GroupContextInput(by_audit_id={unresolved.audit_id: unresolved})).status == "UNABLE"


@pytest.mark.usefixtures("frozen_uaes_proofs")
def test_scl_unread_table_does_not_hide_a_missing_signature_in_the_pdf(tmp_path, monkeypatch):
    from contextlib import nullcontext

    import fitz

    path = tmp_path / "signatures.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=340, height=160)
        page.draw_rect((20, 60, 320, 61), color=None, fill=(0, 0, 0))
        for x, label in ((20, "Approvedby"), (120, "Checkedby"), (220, "Preparedby")):
            page.draw_rect((x, 120, x + 100, 140), color=None, fill=(0.9, 0.9, 0.9))
            page.insert_text((x + 4, 134), label)
        pdf.save(path)

    def read(*, images, prompt, response_schema):
        # Only the approval cell bears the seal. Neither of the other signatures can fill the preparer's cell.
        assert len(images) == 1 and sum(label in prompt for label in ("Approvedby", "Checkedby", "Preparedby")) == 1
        return {key: ("Approvedby" in prompt if key == "stamp" else "Preparedby" not in prompt) for key in response_schema["schema"]["properties"]}

    monkeypatch.setattr("audit.checker_lib.uaes.tables.table_view", lambda *args: nullcontext((None, None, "未定位表格")))
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.can_observe_images", lambda: True)
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", read)
    item = required_fields_and_marks(path)
    assert item.status == "NG", item.suggestions
    points = item.proof.proof_points()
    assert any(isinstance(p, UnreadGap) and "表头" in p.scope_label for p in points)
    (missing,) = (p for p in points if isinstance(p, ScopeDefect))
    assert "编制" in missing.requirement and missing.sources[0].locator.region == (220, 61, 320, 140)


def test_mixed_ids_cannot_prove_presence_for_the_whole_batch(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", None, "长度", "11±1", None], ["Valve-81", "3", "宽度", "5±1", "SC"]])
    result = required_record_fields(source)
    assert result.status == "UNABLE"
    assert "Valve-81" in result.suggestions and "Valve-82" in result.suggestions
    # What was read is said per part number; asked is this clause's conclusion on the rows of the part submitted (a
    # fact of the batch, not asked of each list), at the rows across the four fields.
    proof = checked_proof(result, source.name)
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and gap.point_id == "part-scope-selection"
    (question,) = proof.fact_questions
    assert question.prompt == (
        "清单按零件号分开读到（编号、特性名称、特性及公差、特性类型）：Valve-81的2行（第3～5行间）都填了；Valve-82的1行（第4行）中，第4行的编号、特性类型空着。"
        "按本次送审的零件号，这份清单该零件号的行是否都填了编号、特性名称、特性及公差、特性类型？"
    )
    assert (question.answer_type, question.locator.sheet, question.locator.start, question.locator.end) == ("text", "Ax-特殊特性清单", "A3", "E5")


def test_a_master_list_of_many_part_numbers_is_asked_briefly_and_stays_unable(tmp_path):
    rows = [[f"Valve-{index:03d}", str(index), "行程", "25±0.3", "CC"] for index in range(120)]
    result = required_record_fields(submitted(tmp_path, rows))
    assert result.status == "UNABLE"
    (question,) = result.fact_questions
    assert question.prompt.startswith("清单按零件号分开读到") and "Valve-007的1行（第10行）都填了；另有112个零件号的行。" in question.prompt


def test_body_code_is_a_part_column_even_when_the_cover_has_no_number(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"]], ("Code", "编号", "特性名称", "规格/公差", "分类"))
    item = required_record_fields(source)
    assert item.status == "PASS" and "按本件号Valve-81过滤" in item.suggestions


def test_missing_tolerance_column_keeps_process_rows_and_checks_their_numbers(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", None, "CC"], ["Valve-81", None, None, "温度", "SC"]], ("零件号", "编号", "产品特殊特性", "过程特殊特性", "分类"))
    item = required_record_fields(source)
    assert "参与判定2行" in item.suggestions
    points = checked_proof(item, source.name).proof_points()
    assert [p.point_id for p in points if isinstance(p, ScopeDefect)] == ["column:特性及公差"]
    assert [p.source.locator.cell for p in points if isinstance(p, TargetDefect)] == ["B4"]


def test_revision_caption_is_not_an_extra_numbered_feature(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], [None, 1, "首版", "2026/06/01", "A"], [None, "序号", "改版理由", "日期", "版本"]])
    item = required_record_fields(source)
    assert item.status == "PASS" and "参与判定1行" in item.suggestions


def test_one_part_number_with_blank_rows_is_not_asked_as_a_mixed_list(tmp_path):
    # Rows write one part number, some none: the part is unsettled, but no "several part numbers" question is asked.
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], [None, "2", "长度", "11±1", "SC"]])
    result = required_record_fields(source)
    assert result.status == "UNABLE" and not result.fact_questions


def test_a_resolved_reference_of_another_number_proves_a_mixed_list_mismatch_despite_an_unread_drawing(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", "2", "长度", "11±1", "SC"]])
    book = Workbook()
    book.active.title = "PGQP1"
    book.active.append(["Part No/零件号:", "Valve-80"])
    book.save(tmp_path / "pg.xlsx")
    book.close()
    drawing = tmp_path / "drawing.xlsx"
    Workbook().save(drawing)
    pg = AuditInput(audit_id="pg", file_url=str(tmp_path / "pg.xlsx"), file_metadata={"role": "reference"})
    unread = AuditInput(audit_id="drawing", file_url=str(drawing))
    result = reciprocal_coverage(source, GroupContextInput(by_doc_type={"E12": [pg]}, by_audit_id={"pg": pg, "drawing": unread}))
    assert result.status == "NG", result.suggestions
    assert "零件号不一致" in result.suggestions and "Valve-80" in result.suggestions
    assert not result.proof.relation_checks
    assert all(point.authority_side is None for point in result.proof.proof_points() if isinstance(point, ConflictDefect))


@pytest.mark.usefixtures("frozen_uaes_proofs")
@pytest.mark.parametrize(("baseline", "mark"), [("图纸", "SC"), ("PGQP1", "SC"), ("PGQP1", "SC/1"), ("PGQP1", "1")])
def test_the_paired_feature_class_uses_the_declared_baseline(tmp_path, monkeypatch, baseline, mark):
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "CC"]])
    if baseline == "PGQP1":
        path = tmp_path / "baseline.xlsx"
        book = Workbook()
        book.active.title = "PGQP1"
        book.active.append(["Part No/零件号:", "Valve-81"])
        book.active.append(["Items/项目", "SC/特殊特性", "规格/公差", "Measuring Equipment\n测量设备"])
        book.active.append(["孔径", mark, "10±1", "卡尺"])
        book.save(path)
        book.close()
    else:
        path = tmp_path / "baseline.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page(width=200, height=200)
            for y, line in ((20, "Drawing"), (155, "Part No.: Valve-81"), (175, "Part Name: Valve")):
                page.insert_text((10, y), line)
            pdf.save(path)
        monkeypatch.setattr(
            "audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts",
            lambda **_kwargs: {"complete": True, "items": [{"bbox": [100, 400, 200, 500], "frame": [205, 400, 600, 500], "name": "孔径", "dimension": "10±1", "mark": "SC", "view": ""}]},
        )
    peer = AuditInput(audit_id="baseline", file_url=str(path))
    group = GroupContextInput(by_doc_type={"E12" if baseline == "PGQP1" else baseline: [peer]}, by_audit_id={peer.audit_id: peer})
    result = reciprocal_coverage(source, group)
    if mark in {"SC/1", "1"}:
        assert result.status == "PASS", result.suggestions
        return
    assert result.status == "NG", result.suggestions
    (point,) = [point for point in result.proof.proof_points() if isinstance(point, ConflictDefect)]
    (relation,) = result.proof.relation_checks
    assert relation.binds(point) and point.authority_side == "left"
    assert (point.left_role, point.left_value, point.left_source.file_version_id) == (baseline, "SC", peer.audit_id)
    assert (point.right_role, point.right_value, point.right_source.file_version_id, point.right_source.locator.cell) == ("清单", "CC", source.name, "E3")


def test_a_mixed_list_with_no_drawing_or_pgqp1_says_which_file_writes_which_number_and_where(tmp_path):
    source = submitted(tmp_path, [["Valve-81", "1", "行程", "25±0.3", "CC"], ["Valve-82", "2", "长度", "11±1", "SC"]])
    peers = {}
    # A control plan's header form writes its number under the label: said, never used to settle the part.
    for name, rows in (("flow.xlsx", [["零件号:", "Valve-81"]]), ("bom.xlsx", [["零件号:", "Valve-90"]]), ("cp.xlsx", [["Part Number零件号"], ["Valve-82"]])):
        book = Workbook()
        book.active.title = "表"
        for row in rows:
            book.active.append(row)
        book.save(tmp_path / name)
        book.close()
        peers[name] = AuditInput(audit_id=name, file_url=str(tmp_path / name))
    batch = GroupContextInput(by_doc_type={"过程流程图": [peers["flow.xlsx"]], "材料产品及分供清单": [peers["bom.xlsx"]], "控制计划": [peers["cp.xlsx"]]}, by_audit_id=peers)
    result = reciprocal_coverage(source, batch)
    assert result.status == "NG", result.suggestions
    point, drawing, plan = checked_proof(result, source.name, *peers).proof_points()
    assert isinstance(point, ScopeDefect) and point.merge_scope == "batch" and point.scope.is_complete
    assert all(isinstance(item, SupplyDefect) for item in (drawing, plan))
    assert point.point_id == "own-part" and point.requirement == "确定本次送审的零件号，各文件写成同一个；特殊特性清单可以保留其他零件号的行，但须有本次送审零件号的行"
    # The drawing and the PGQP1 to hand in are documents to hand in, not words of this fix.
    assert [(item.mode, item.document, item.part_number) for item in (drawing, plan)] == [("missing", "图纸", None), ("missing", "采购件质量计划（PGQP1）", None)]
    # Plain words: which file writes which number; never that the audit could not settle it. The list's own rows (it may
    # mix part numbers) are not a place to change: neither said nor cited, so every list of the batch says it alike.
    assert point.observation == "同批各文件写的零件号不一致：《flow.xlsx》写Valve-81，《cp.xlsx》写Valve-82，《bom.xlsx》写Valve-90"
    # The other files' cells the supplier makes one.
    sites = [{**src.locator.model_dump(mode="json"), "file_version_id": src.file_version_id} for src in point.sources]
    assert [(site.get("file_version_id"), site["sheet"], site.get("cell")) for site in sites] == [("flow.xlsx", "表", "B1"), ("cp.xlsx", "表", "A2"), ("bom.xlsx", "表", "B1")]
    # SCL:2 asks one question of this list: what it read per part number, then which part is submitted.
    (question,) = required_record_fields(source, batch).fact_questions
    assert question.field == "part-rows" and question.prompt.startswith("清单按零件号分开读到")
    assert question.prompt.endswith("；没有Valve-90的行（《bom.xlsx》写的零件号）。按本次送审的零件号，这份清单该零件号的行是否都填了编号、特性名称、特性及公差、特性类型？")


@pytest.mark.parametrize(("second_mark", "confirmed"), [("3", True), ("5", False), (None, False)])
def test_drawing_feature_needs_two_independent_observations_of_the_same_mark(tmp_path, monkeypatch, second_mark, confirmed):
    from audit.checker_lib.uaes.special_characteristics import read_feature_list
    from documents.ocr.observation import current_ocr_observation
    from documents.original import Original

    path = tmp_path / "drawing.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page(width=200, height=200)
        page.insert_text((10, 20), "Drawing")
        pdf.save(path)
    observed = []

    def provider(*, images, prompt, response_schema):
        observed.append(current_ocr_observation())
        mark = "3" if len(observed) == 1 else second_mark
        return {"complete": True, "items": [{"bbox": [100, 400, 200, 500], "frame": [205, 400, 600, 500], "name": "孔径", "dimension": "10±1", "mark": mark, "view": ""}]}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", provider)
    source = submitted(tmp_path, [["Valve-81", "1", "孔径", "10±1", "3"]])
    with read_feature_list(Original("list", source), GroupContextInput()) as form:
        result, pending = form.drawing_marks(AuditInput(audit_id="drawing", file_url=str(path)))
        assert any(p.file_version_id == "drawing" for p in form.tables.reads.sources)
    assert observed == [1, 2]
    assert current_ocr_observation() is None
    assert bool(result) is confirmed
    assert bool(pending) is not confirmed
